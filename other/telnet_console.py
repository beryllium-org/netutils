from time import sleep

IAC = 255
DONT = 254
DO = 253
WONT = 252
WILL = 251
SB = 250
SE = 240

OPT_ECHO = 1  # RFC 857
OPT_SGA = 3  # RFC 855
OPT_TTYPE = 24  # RFC 1091

_ST_DATA = 0
_ST_IAC = 1
_ST_NEG = 2
_ST_SB = 3
_ST_SBIAC = 4


class telnet_console:
    def __init__(self, socket, ip, maxbuf=64, backlog=2, timeout=0, port=23) -> None:
        self._socket = socket
        self._socket.settimeout(timeout)
        # a VM reload kills the old server without running deinit, leaving the
        # port bound/TIME_WAIT: release it if the socket allows, then retry
        try:
            self._socket.setsockopt(0x0001, 0x0002, 1)  # SOL_SOCKET, SO_REUSEADDR
        except (AttributeError, NotImplementedError, OSError):
            pass
        for _ in range(25):
            try:
                self._socket.bind((ip, port))
                break
            except OSError as err:
                if err.errno != 112:
                    raise
                sleep(0.2)
        else:
            raise OSError(112)  # port still held after 5s
        self._socket.listen(backlog)
        self._conn = None
        self._client = None
        self._rx_buf = bytearray(maxbuf)
        self._ps_buf = bytearray()
        self._tx_buf = bytearray()
        self._maxbuf = maxbuf
        self._ps_cap = maxbuf * 8
        self._st = _ST_DATA
        self._pverb = 0
        self._sb_len = 0
        self._refused = set()
        self._neg_reset()

    def _neg_reset(self) -> None:
        # per option: [want from us, we stated WILL, want from them, we stated DO]
        self._neg = {
            OPT_ECHO: [True, False, False, False],
            OPT_SGA: [True, False, True, False],
            OPT_TTYPE: [False, False, True, False],
        }

    # ---- wire helpers ----

    def _wire(self, verb, opt) -> None:
        self._send(bytes((IAC, verb, opt)))

    def _send(self, data) -> None:
        if self._conn is None:
            return
        try:
            self._conn.send(data)
        except OSError:
            pass

    def _on_cmd(self, verb, opt) -> None:
        neg = self._neg.get(opt)
        if neg is None:
            # unknown option: one polite refusal per offer, never a reply to a reply
            if opt in self._refused:
                return
            self._refused.add(opt)
            if verb == WILL:
                self._wire(DONT, opt)
            elif verb == DO:
                self._wire(WONT, opt)
            return
        want_us, off_us, want_them, off_them = neg
        if verb == DO:
            if not want_us and not off_us:
                self._wire(WONT, opt)
            off_us = True
        elif verb == DONT:
            # withdrawal of our WILL, or a refusal: never refused itself
            off_us = False
        elif verb == WILL:
            if want_them and not off_them:
                self._wire(DO, opt)
            elif not want_them and not off_them:
                self._wire(DONT, opt)
            off_them = True
        elif verb == WONT:
            # RFC 1143: a WONT is never refused; stay silent
            off_them = False
        self._neg[opt] = [want_us, off_us, want_them, off_them]

    # ---- parser: incremental, state survives packet boundaries ----

    def _parse(self, buf, size) -> None:
        i = 0
        while i < size:
            b = buf[i]
            i += 1
            if self._st == _ST_DATA:
                if b == IAC:
                    self._st = _ST_IAC
                elif len(self._ps_buf) < self._ps_cap:
                    self._ps_buf.append(b)
            elif self._st == _ST_IAC:
                if b == IAC:  # escaped literal 255
                    self._st = _ST_DATA
                    if len(self._ps_buf) < self._ps_cap:
                        self._ps_buf.append(b)
                elif b == SB:
                    self._st = _ST_SB
                    self._sb_len = 0
                elif b in (WILL, WONT, DO, DONT):
                    self._pverb = b
                    self._st = _ST_NEG
                else:
                    # NOP, GA, BRK and friends carry no argument
                    self._st = _ST_DATA
            elif self._st == _ST_NEG:
                self._on_cmd(self._pverb, b)
                self._st = _ST_DATA
            elif self._st == _ST_SB:
                self._sb_len += 1
                if self._sb_len > self._ps_cap // 4:
                    self._st = _ST_DATA  # broken client: never saw IAC SE, resync
                elif b == IAC:
                    self._st = _ST_SBIAC
            elif self._st == _ST_SBIAC:
                self._sb_len += 1
                if b == SE:
                    self._st = _ST_DATA
                else:
                    self._st = _ST_SB  # escaped data byte or subneg payload

    # ---- connection lifecycle ----

    def _connect(self) -> None:
        if self._conn is not None:
            return
        try:
            conn, client = self._socket.accept()
        except OSError:
            return
        conn.settimeout(10)
        conn.setblocking(True)
        self._conn = conn
        self._client = client
        self._neg_reset()
        self._st = _ST_DATA
        # the server leads: offer echo and SGA, ask for the terminal type
        for verb, opt in ((WILL, OPT_ECHO), (WILL, OPT_SGA), (DO, OPT_TTYPE)):
            self._neg[opt][1 if verb == WILL else 3] = True
            self._wire(verb, opt)
        conn.settimeout(0)
        conn.setblocking(False)

    def _rt(self) -> None:
        sent = 0
        while sent != len(self._tx_buf):
            try:
                sent += self._conn.send(memoryview(self._tx_buf)[sent:])
            except BrokenPipeError:
                self.disconnect()
                break
            except OSError:
                sleep(0.001)
        self._tx_buf = bytearray()

    def disconnect(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
            self._client = None
        # never leak a previous session's I/O into the next client
        self._ps_buf = bytearray()
        self._tx_buf = bytearray()

    @property
    def connected(self) -> bool:
        self._connect()
        return self._conn is not None

    @property
    def client(self):
        return self._client if self.connected else None

    def _rr(self) -> None:
        if self.connected:
            try:
                while True:
                    size = self._conn.recv_into(self._rx_buf, self._maxbuf)
                    if size == 0:  # peer closed
                        self.disconnect()
                        return
                    self._parse(self._rx_buf, size)
            except OSError:
                pass

    @property
    def in_waiting(self) -> int:
        if self.connected:
            self._rr()
            return len(self._ps_buf)
        return 0

    def out_waiting(self) -> int:
        return len(self._tx_buf)

    def reset_input_buffer(self) -> None:
        self._ps_buf = bytearray()

    def reset_output_buffer(self) -> None:
        self._tx_buf = bytearray()

    def read(self, count=None):
        if not self.connected:
            return None
        if count is None:
            self._rr()
            count = len(self._ps_buf)
        else:
            while len(self._ps_buf) < count:
                before = len(self._ps_buf)
                self._rr()
                if len(self._ps_buf) == before or not self.connected:
                    break  # drained: never spin on a count that may not come
        res = bytes(memoryview(self._ps_buf)[:count])
        self._ps_buf = self._ps_buf[count:]
        return res

    def write(self, data="") -> int:
        if isinstance(data, bytes):
            data = bytes(data).replace(b"\xff", b"\xff\xff")  # IAC escaping
        self._tx_buf += data
        if self.connected:
            self._rt()
        return len(data)

    def deinit(self) -> None:
        self.disconnect()
        try:
            self._socket.close()  # release the listener so setup can run again
        except OSError:
            pass
        sleep(1.4)
