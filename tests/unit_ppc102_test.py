"""
Unit tests for the PPC102 piezo controller.

The PPC102 speaks the Thorlabs APT binary protocol. These tests replace the
TCP socket with a small fake controller that keeps per-channel state and
answers the request messages the driver uses, so the public methods are
exercised end to end (packet building, sending, reading and parsing) without
hardware.
"""
# pylint: disable=protected-access,redefined-outer-name,too-many-public-methods
import socket
import struct
from collections import deque
from errno import EISCONN, ECONNREFUSED
from unittest.mock import MagicMock

import pytest

import ppc102
from ppc102 import Ppc102Controller

pytestmark = pytest.mark.unit

HOST = 0x01


def chan_of(dest: int) -> int:
    """Channel number (1 or 2) from a destination byte such as 0x21 or 0xA2."""
    return (dest & 0x7F) - 0x20


class FakePpcSocket:  # pylint: disable=too-many-instance-attributes
    """A stand-in socket that answers like a two-channel PPC102."""

    def __init__(self):
        self.sent = []
        self.replies = deque()
        self.blocking = True
        self.timeout = None
        self.mute = False          # when True, never reply to requests
        self.enable = {1: 1, 2: 1}
        self.loop = {1: 1, 2: 1}
        self.volts = {1: 0, 2: 0}          # counts
        self.pos = {1: 16384, 2: 16384}    # counts, 0..32767
        self.max_volts = {1: 1500, 2: 1500}  # decivolts
        self.travel = {1: 20, 2: 20}
        self.status = {1: 0, 2: 0}
        self.digout = {1: 0, 2: 0}
        self.bays = {0: 1, 1: 1}
        self.notch = {1: (1, 100.0, 5.0, 1, 200.0, 7.5, 2),
                      2: (2, 300.0, 9.0, 2, 400.0, 0.5, 1)}

    # socket API used by the controller -----------------------------------
    def settimeout(self, value):
        """Record the timeout."""
        self.timeout = value

    def connect(self, _addr):
        """Accept every connection."""

    def setblocking(self, flag):
        """Record blocking mode."""
        self.blocking = flag

    def shutdown(self, _how):
        """Nothing to shut down."""

    def close(self):
        """Nothing to close."""

    def recv(self, _size):
        """Return one queued reply; behave like a real socket when empty."""
        if self.replies:
            return self.replies.popleft()
        if not self.blocking:
            raise BlockingIOError
        raise socket.timeout("timed out")

    def sendall(self, msg: bytes):
        """Decode an APT message, update state and queue any reply."""
        self.sent.append(bytes(msg))
        reply = self._handle(bytes(msg))
        if reply is not None and not self.mute:
            self.replies.append(reply)

    # protocol ---------------------------------------------------------------
    # pylint: disable=too-many-return-statements,too-many-branches
    def _handle(self, msg: bytes):
        msg_id = msg[0] | (msg[1] << 8)
        p1, p2, dest = msg[2], msg[3], msg[4]
        ch = chan_of(dest)
        if msg_id == 0x0210:                         # SET_CHANENABLESTATE
            self.enable[ch] = p2
        elif msg_id == 0x0211:                       # REQ_CHANENABLESTATE
            return bytes([0x12, 0x02, 0x01, self.enable[ch], HOST, dest])
        elif msg_id == 0x0213:                       # SET_DIGOUTPUTS
            self.digout[ch] = p1
        elif msg_id == 0x0214:                       # REQ_DIGOUTPUTS
            return bytes([0x15, 0x02, self.digout[ch], 0x00, HOST, dest])
        elif msg_id == 0x0060:                       # RACK_REQ_BAYUSED
            return bytes([0x61, 0x00, p1, self.bays.get(p1, 2), HOST, 0x11])
        elif msg_id == 0x0640:                       # SET_POSCONTROLMODE
            self.loop[ch] = p2
        elif msg_id == 0x0641:                       # REQ_POSCONTROLMODE
            return bytes([0x42, 0x06, 0x01, self.loop[ch], HOST, dest])
        elif msg_id == 0x0643:                       # SET_OUTPUTVOLTS
            self.volts[ch] = struct.unpack("<h", msg[8:10])[0]
        elif msg_id == 0x0644:                       # REQ_OUTPUTVOLTS
            return self._long(0x45, dest, struct.pack("<Hh", 1, self.volts[ch]))
        elif msg_id == 0x0646:                       # SET_OUTPUTPOS
            self.pos[ch] = struct.unpack("<H", msg[8:10])[0]
        elif msg_id == 0x0647:                       # REQ_OUTPUTPOS
            return self._long(0x48, dest, struct.pack("<HH", 1, self.pos[ch]))
        elif msg_id == 0x0650:                       # REQ_MAXTRAVEL
            return self._long(0x51, dest, struct.pack("<HH", 1, self.travel[ch]))
        elif msg_id == 0x065B:                       # REQ_PZSTATUSBITS
            return self._long(0x5C, dest, struct.pack("<HI", 1, self.status[ch]))
        elif msg_id == 0x0660:                       # REQ_PZSTATUSUPDATE
            data = struct.pack("<HhHI", 1, self.volts[ch], self.pos[ch], self.status[ch])
            return self._long(0x61, dest, data)
        elif msg_id == 0x0680:                       # SET_OUTPUTMAXVOLTS
            self.max_volts[ch] = struct.unpack("<H", msg[8:10])[0]
        elif msg_id == 0x0681:                       # REQ_OUTPUTMAXVOLTS
            return self._long(0x82, dest, struct.pack("<HHH", 1, self.max_volts[ch], 0))
        elif msg_id == 0x0694:                       # REQ_PPC_NOTCHPARAMS
            n = self.notch[ch]
            data = struct.pack("<HHffHffH", 1, *n)
            return self._long(0x95, dest, data)
        elif msg_id == 0x0697:                       # REQ_PPC_IOSETTINGS
            return self._long(0x98, dest, struct.pack("<HHHHHHH", 1, 2, 3, 4, 5, 6, 7))
        return None

    @staticmethod
    def _long(msg_lo: int, dest: int, data: bytes) -> bytes:
        """Build a long (header + data) reply to the host."""
        return bytes([msg_lo, 0x06, len(data), 0x00, HOST | 0x80, dest & 0x7F]) + data


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """The driver sleeps after every message; skip that in tests."""
    monkeypatch.setattr(ppc102.time, "sleep", lambda _s: None)


@pytest.fixture
def fake_sock(monkeypatch):
    """Patch socket creation so every new socket is the same fake."""
    sock = FakePpcSocket()
    monkeypatch.setattr(ppc102.socket, "socket", lambda *a, **k: sock)
    return sock


@pytest.fixture
def ppc(fake_sock):  # pylint: disable=unused-argument
    """A connected controller backed by the fake socket."""
    dev = Ppc102Controller(log=False, timeout=1.5)
    dev.connect("192.168.29.100", 10012)
    assert dev.is_connected()
    return dev


@pytest.fixture
def offline():
    """A controller that was never connected."""
    return Ppc102Controller(log=False)


def ids_sent(sock):
    """Two-byte message ids of everything the driver sent."""
    return [m[0] | (m[1] << 8) for m in sock.sent]


# --- connection ---------------------------------------------------------------

class TestConnection:
    """connect() / disconnect() / raw I/O"""

    def test_initial_state(self, offline):
        """A new controller is disconnected with no socket."""
        assert offline.sock is None
        assert offline.is_connected() is False
        assert offline.timeout == 2.0
        assert offline._v_max == Ppc102Controller.V_MAX_DEFAULT

    def test_connect(self, ppc, fake_sock):
        """connect() stores the address and applies the timeout."""
        assert ppc.host == "192.168.29.100"
        assert ppc.port == 10012
        assert fake_sock.timeout == 1.5
        assert fake_sock.blocking is True

    def test_connect_clears_stale_buffer(self, fake_sock):
        """Unread data from before the connection is discarded."""
        fake_sock.replies.extend([b"\x01\x02", b"\x03"])
        dev = Ppc102Controller(log=False)
        dev.connect("192.168.29.100", 10012)
        assert not fake_sock.replies

    @pytest.mark.parametrize("params", [(10012, 10012), ("host", "10012"), ("host", 1.5)])
    def test_connect_bad_params(self, fake_sock, params):
        """Invalid parameters never open a socket."""
        dev = Ppc102Controller(log=False)
        dev.connect(*params)
        assert dev.sock is None
        assert dev.is_connected() is False
        assert fake_sock.sent == []

    def test_connect_refused(self, monkeypatch):
        """A refused connection leaves the controller disconnected."""
        sock = MagicMock()
        sock.connect.side_effect = OSError(ECONNREFUSED, "Connection refused")
        monkeypatch.setattr(ppc102.socket, "socket", lambda *a, **k: sock)
        dev = Ppc102Controller(log=False)
        dev.connect("127.0.0.1", 1)
        assert dev.is_connected() is False

    def test_connect_already_connected(self, monkeypatch):
        """EISCONN counts as connected."""
        sock = MagicMock()
        sock.connect.side_effect = OSError(EISCONN, "Already connected")
        sock.recv.side_effect = BlockingIOError
        monkeypatch.setattr(ppc102.socket, "socket", lambda *a, **k: sock)
        dev = Ppc102Controller(log=False)
        dev.connect("127.0.0.1", 10012)
        assert dev.is_connected() is True

    def test_disconnect(self, ppc):
        """disconnect() drops the socket."""
        ppc.disconnect()
        assert ppc.sock is None
        assert ppc.is_connected() is False

    def test_disconnect_when_not_connected(self, offline):
        """Disconnecting twice is harmless and only warns."""
        offline.disconnect()
        assert offline.is_connected() is False
        assert "Already disconnected" in offline.get_status()[1]

    def test_disconnect_socket_error(self, ppc, monkeypatch):
        """An OSError while closing still leaves a clean state."""
        monkeypatch.setattr(ppc.sock, "shutdown", MagicMock(side_effect=OSError("boom")))
        ppc.disconnect()
        assert ppc.sock is None
        assert ppc.is_connected() is False
        assert ppc.get_status()[0] == -1

    def test_send_command(self, ppc, fake_sock):
        """_send_command() writes the raw bytes."""
        assert ppc._send_command(b"\x05\x00\x00\x00\x11\x01") is True
        assert fake_sock.sent == [b"\x05\x00\x00\x00\x11\x01"]

    def test_send_command_offline(self, offline):
        """Sending while disconnected fails cleanly."""
        assert offline._send_command(b"\x00") is False

    def test_send_command_socket_error(self, ppc, monkeypatch):
        """A socket error while sending returns False and releases the lock."""
        monkeypatch.setattr(ppc.sock, "sendall", MagicMock(side_effect=socket.error("x")))
        assert ppc._send_command(b"\x00") is False
        assert not ppc.lock.locked()

    def test_read_reply_hex_strings(self, ppc, fake_sock):
        """_read_reply() returns the bytes as '0xNN' strings."""
        fake_sock.replies.append(bytes([0x12, 0x02, 0xAB]))
        assert ppc._read_reply() == ["0x12", "0x02", "0xAB"]

    def test_read_reply_timeout(self, ppc):
        """A timeout gives an empty list."""
        assert ppc._read_reply() == []
        assert ppc.get_status()[0] == -1

    def test_read_reply_socket_error(self, ppc, monkeypatch):
        """Other socket errors also give an empty list."""
        monkeypatch.setattr(ppc.sock, "recv", MagicMock(side_effect=OSError("reset")))
        assert ppc._read_reply() == []

    def test_read_reply_offline(self, offline):
        """Reading while disconnected gives an empty list."""
        assert offline._read_reply() == []


# --- not connected / bad channel guards ----------------------------------------

OFFLINE_CASES = [
    ("set_enable", {}, False),
    ("get_enable", {}, None),
    ("set_loop", {}, False),
    ("get_loop", {}, -1),
    ("set_output_volts", {}, False),
    ("get_output_volts", {}, None),
    ("set_pos", {}, False),
    ("get_pos", {}, None),
    ("get_max_travel", {}, None),
    ("get_status_bits", {}, None),
    ("get_status_update", {}, None),
    ("set_max_output_voltage", {}, False),
    ("get_max_output_voltage", {}, None),
    ("get_rack_bay_used", {}, False),
    ("_set_digital_outputs", {}, False),
    ("_get_digital_outputs", {}, None),
    ("_hw_start_update_msgs", {}, False),
    ("_hw_stop_update_msgs", {}, False),
    ("_get_ppc_notchparams", {}, None),
    ("_get_ppc_iosettings", {}, None),
    ("_set_ppc_notchparams", {"channel": 1, "filter_no": 1, "filter_1fc": 100.0,
                              "filter_1q": 5.0, "notch_filter1_on": True,
                              "filter_2fc": 200.0, "filter_2q": 5.0,
                              "notch_filter2_on": False}, False),
]


@pytest.mark.parametrize("method, kwargs, expected", OFFLINE_CASES,
                         ids=[c[0] for c in OFFLINE_CASES])
def test_methods_refuse_when_offline(offline, method, kwargs, expected):
    """Every command checks the connection first and returns a failure value."""
    assert getattr(offline, method)(**kwargs) == expected
    assert offline.get_status()[0] == -1


def test_get_limits_offline(offline):
    """No enabled channels can be found while offline."""
    assert offline.get_limits() == {}


BAD_CHANNEL_CASES = [
    ("set_enable", {"channel": 3}, False),
    ("get_enable", {"channel": 3}, None),
    ("set_loop", {"channel": 3}, False),
    ("get_loop", {"channel": 3}, -1),
    ("set_output_volts", {"channel": 0}, False),
    ("get_output_volts", {"channel": 0}, None),
    ("set_pos", {"channel": 0}, False),
    ("get_pos", {"channel": 3}, None),
    ("get_max_travel", {"channel": 0}, None),
    ("get_status_bits", {"channel": 3}, None),
    ("get_status_update", {"channel": -1}, None),
    ("set_max_output_voltage", {"channel": 0}, False),
    ("get_max_output_voltage", {"channel": 3}, None),
    ("_set_digital_outputs", {"channel": 0}, False),
    ("_get_digital_outputs", {"channel": 3}, None),
    ("_get_ppc_notchparams", {"channel": 3}, None),
    ("_get_ppc_iosettings", {"channel": 0}, None),
]


@pytest.mark.parametrize("method, kwargs, expected", BAD_CHANNEL_CASES,
                         ids=[f"{c[0]}-{c[1]['channel']}" for c in BAD_CHANNEL_CASES])
def test_methods_reject_bad_channel(ppc, fake_sock, method, kwargs, expected):
    """An invalid channel is refused before anything is sent."""
    assert getattr(ppc, method)(**kwargs) == expected
    assert fake_sock.sent == []
    assert ppc.get_status()[0] == -1


# --- enable ------------------------------------------------------------------

class TestEnable:
    """set_enable() / get_enable()"""

    @pytest.mark.parametrize("channel", [1, 2])
    def test_set_enable_packet(self, ppc, fake_sock, channel):
        """MGMSG_MOD_SET_CHANENABLESTATE is built for the right channel."""
        assert ppc.set_enable(channel=channel, enable=2) is True
        assert fake_sock.sent == [bytes([0x10, 0x02, 0x01, 0x02, 0x20 + channel, 0x01])]

    def test_set_enable_both(self, ppc, fake_sock):
        """channel=0 addresses both channels."""
        assert ppc.set_enable(channel=0, enable=2) is True
        assert fake_sock.enable == {1: 2, 2: 2}
        assert [m[4] for m in fake_sock.sent] == [0x21, 0x22]

    @pytest.mark.parametrize("enable", [0, 3, -1])
    def test_set_enable_bad_state(self, ppc, fake_sock, enable):
        """Only 1 (enable) and 2 (disable) are accepted."""
        assert ppc.set_enable(channel=1, enable=enable) is False
        assert fake_sock.sent == []

    @pytest.mark.parametrize("state", [1, 2])
    def test_get_enable(self, ppc, fake_sock, state):
        """get_enable() returns the state byte for one channel."""
        fake_sock.enable[2] = state
        assert ppc.get_enable(channel=2) == state
        assert fake_sock.sent == [bytes([0x11, 0x02, 0x01, 0x00, 0x22, 0x01])]

    def test_get_enable_both(self, ppc, fake_sock):
        """channel=0 returns a tuple for both channels."""
        fake_sock.enable = {1: 1, 2: 2}
        assert ppc.get_enable(channel=0) == (1, 2)

    def test_get_enable_no_reply(self, ppc, fake_sock):
        """An empty reply gives None."""
        fake_sock.mute = True
        assert ppc.get_enable(channel=1) is None

    def test_get_enable_both_short_reply(self, ppc, fake_sock, monkeypatch):
        """A reply of the wrong length gives None for channel=0."""
        monkeypatch.setattr(ppc, "_read_reply",
                            lambda: ["0x12", "0x02", "0x01", "0x01", "0x01"])
        assert ppc.get_enable(channel=0) is None
        assert fake_sock.sent  # the request was still sent


# --- loop --------------------------------------------------------------------

class TestLoop:
    """set_loop() / get_loop() / close_loop() / is_loop_closed()"""

    @pytest.mark.parametrize("loop", [1, 2, 3, 4])
    def test_set_loop(self, ppc, fake_sock, loop):
        """MGMSG_PZ_SET_POSCONTROLMODE carries the requested mode."""
        assert ppc.set_loop(channel=1, loop=loop) is True
        assert fake_sock.sent[-1] == bytes([0x40, 0x06, 0x01, loop, 0x21, 0x01])
        assert fake_sock.loop[1] == loop

    def test_set_loop_both(self, ppc, fake_sock):
        """channel=0 sets both loops."""
        assert ppc.set_loop(channel=0, loop=2) is True
        assert fake_sock.loop == {1: 2, 2: 2}

    @pytest.mark.parametrize("loop", [0, 5])
    def test_set_loop_bad_mode(self, ppc, fake_sock, loop):
        """Loop modes outside 1..4 are refused."""
        assert ppc.set_loop(channel=1, loop=loop) is False
        assert fake_sock.sent == []

    def test_set_loop_requires_enable(self, ppc, fake_sock):
        """A disabled channel cannot change loop mode."""
        fake_sock.enable[1] = Ppc102Controller.CHAN_DISABLED
        assert ppc.set_loop(channel=1, loop=2) is False
        assert fake_sock.loop[1] == 1
        assert 0x0640 not in ids_sent(fake_sock)

    def test_set_loop_both_requires_enable(self, ppc, fake_sock):
        """channel=0 needs both channels enabled."""
        fake_sock.enable[2] = Ppc102Controller.CHAN_DISABLED
        assert ppc.set_loop(channel=0, loop=2) is False
        assert fake_sock.loop == {1: 1, 2: 1}

    def test_get_loop(self, ppc, fake_sock):
        """get_loop() reads the mode for one channel."""
        fake_sock.loop[2] = 2
        assert ppc.get_loop(channel=2) == 2

    def test_get_loop_both(self, ppc, fake_sock):
        """channel=0 returns a tuple."""
        fake_sock.loop = {1: 2, 2: 1}
        assert ppc.get_loop(channel=0) == (2, 1)

    def test_get_loop_short_reply(self, ppc, monkeypatch):
        """A reply of the wrong length gives -1."""
        monkeypatch.setattr(ppc, "_read_reply", lambda: ["0x42", "0x06", "0x01", "0x02"])
        assert ppc.get_loop(channel=1) == -1

    def test_get_loop_both_short_reply(self, ppc, monkeypatch):
        """channel=0 gives (-1, -1) on a wrong-length reply."""
        monkeypatch.setattr(ppc, "_read_reply", lambda: ["0x42", "0x06", "0x01", "0x02"])
        assert ppc.get_loop(channel=0) == (-1, -1)

    def test_get_loop_no_reply(self, ppc, fake_sock):
        """No reply at all also gives -1."""
        fake_sock.mute = True
        assert ppc.get_loop(channel=1) == -1

    def test_close_loop(self, ppc, fake_sock):
        """close_loop() closes both channels by default."""
        assert ppc.close_loop() is True
        assert fake_sock.loop == {1: 2, 2: 2}

    @pytest.mark.parametrize("loops, channel, expected", [
        ({1: 2, 2: 2}, 0, True),
        ({1: 2, 2: 1}, 0, False),
        ({1: 2, 2: 1}, 1, True),
        ({1: 2, 2: 1}, 2, False),
    ])
    def test_is_loop_closed(self, ppc, fake_sock, loops, channel, expected):
        """is_loop_closed() is True only if every requested loop is closed."""
        fake_sock.loop = loops
        assert ppc.is_loop_closed(channel) is expected


# --- output voltage ------------------------------------------------------------

class TestVoltage:
    """set_output_volts() / get_output_volts() / max output voltage"""

    @pytest.mark.parametrize("volts, counts", [
        (0, 0), (75, 16384), (150, 32767), (-25, -5461), (37.5, 8192)])
    def test_set_output_volts_conversion(self, ppc, fake_sock, volts, counts):
        """Volts are scaled to signed counts of the 150 V full scale."""
        assert ppc.set_output_volts(channel=1, volts=volts) is True
        packet = fake_sock.sent[-1]
        assert packet[:8] == bytes([0x43, 0x06, 0x04, 0x00, 0xA1, 0x01, 0x01, 0x00])
        assert struct.unpack("<h", packet[8:10])[0] == counts

    def test_set_output_volts_uses_v_max(self, ppc, fake_sock):
        """The conversion follows the configured maximum voltage."""
        ppc._v_max = 75.0
        ppc.set_output_volts(channel=2, volts=75)
        assert fake_sock.volts[2] == 32767
        assert fake_sock.sent[-1][4] == 0xA2

    @pytest.mark.parametrize("volts", [-25.1, 150.1, 1000])
    def test_set_output_volts_out_of_range(self, ppc, fake_sock, volts):
        """Voltages outside V_MIN..V_max are refused."""
        assert ppc.set_output_volts(channel=1, volts=volts) is False
        assert 0x0643 not in ids_sent(fake_sock)

    def test_set_output_volts_needs_open_loop(self, ppc, fake_sock):
        """Voltage cannot be set in closed loop."""
        fake_sock.loop[1] = Ppc102Controller.CLOSED_LOOP
        assert ppc.set_output_volts(channel=1, volts=10) is False
        assert 0x0643 not in ids_sent(fake_sock)

    def test_set_output_volts_needs_enable(self, ppc, fake_sock):
        """Voltage cannot be set on a disabled channel."""
        fake_sock.enable[1] = Ppc102Controller.CHAN_DISABLED
        assert ppc.set_output_volts(channel=1, volts=10) is False
        assert 0x0643 not in ids_sent(fake_sock)

    @pytest.mark.parametrize("volts", [0, 10, 75, 150, -25, -12.5])
    def test_output_volts_round_trip(self, ppc, volts):
        """What is set is what is read back (to count resolution)."""
        assert ppc.set_output_volts(channel=1, volts=volts) is True
        assert ppc.get_output_volts(channel=1) == pytest.approx(volts, abs=150 / 32767)

    def test_get_output_volts_closed_loop(self, ppc, fake_sock):
        """Voltage is only read in open loop."""
        fake_sock.loop[1] = Ppc102Controller.CLOSED_LOOP
        assert ppc.get_output_volts(channel=1) is None
        assert 0x0644 not in ids_sent(fake_sock)

    def test_get_output_volts_bad_length(self, ppc, fake_sock):
        """A reply that is not 10 bytes gives None."""
        real = fake_sock._handle

        def short(msg):
            reply = real(msg)
            return reply[:8] if msg[0] == 0x44 else reply

        fake_sock._handle = short
        assert ppc.get_output_volts(channel=1) is None

    @pytest.mark.parametrize("limit, raw", [(75, 750), (100, 1000), (150, 1500), (0.1, 1)])
    def test_set_max_output_voltage(self, ppc, fake_sock, limit, raw):
        """The limit is sent in tenths of a volt and stored as _v_max."""
        assert ppc.set_max_output_voltage(channel=1, limit=limit) is True
        packet = fake_sock.sent[-1]
        assert packet[:8] == bytes([0x80, 0x06, 0x06, 0x00, 0xA1, 0x01, 0x01, 0x00])
        assert struct.unpack("<H", packet[8:10])[0] == raw
        assert packet[10:12] == b"\x00\x00"
        assert ppc._v_max == raw / 10

    @pytest.mark.parametrize("limit", [0, -5, 150.1, 200])
    def test_set_max_output_voltage_out_of_range(self, ppc, fake_sock, limit):
        """Limits outside (0, 150] V are refused and _v_max is unchanged."""
        assert ppc.set_max_output_voltage(channel=1, limit=limit) is False
        assert fake_sock.sent == []
        assert ppc._v_max == Ppc102Controller.V_MAX_DEFAULT

    def test_get_max_output_voltage(self, ppc, fake_sock):
        """The limit is read back in volts and cached as _v_max."""
        fake_sock.max_volts[2] = 750
        assert ppc.get_max_output_voltage(channel=2) == 75.0
        assert ppc._v_max == 75.0

    def test_max_output_voltage_round_trip(self, ppc):
        """Setting then reading the limit agrees."""
        ppc.set_max_output_voltage(channel=1, limit=100)
        assert ppc.get_max_output_voltage(channel=1) == 100.0

    def test_get_max_output_voltage_no_reply(self, ppc, fake_sock):
        """No reply gives None."""
        fake_sock.mute = True
        assert ppc.get_max_output_voltage(channel=1) is None

    def test_v_max_is_per_instance(self, ppc):
        """Changing one controller's limit does not leak into the class."""
        ppc.set_max_output_voltage(channel=1, limit=75)
        assert Ppc102Controller._v_max == Ppc102Controller.V_MAX_DEFAULT
        assert Ppc102Controller(log=False)._v_max == Ppc102Controller.V_MAX_DEFAULT


# --- position ---------------------------------------------------------------

class TestPosition:
    """set_pos() / get_pos() / limits"""

    @pytest.fixture(autouse=True)
    def closed(self, fake_sock):
        """Positions are only meaningful in closed loop."""
        fake_sock.loop = {1: 2, 2: 2}

    @pytest.mark.parametrize("pos, counts", [
        (-10.0, 0), (0.0, 16384), (10.0, 32767), (5.0, 24575), (-5.0, 8192)])
    def test_set_pos_conversion(self, ppc, fake_sock, pos, counts):
        """-10..+10 mrad maps onto 0..32767 counts."""
        assert ppc.set_pos(channel=1, pos=pos) is True
        packet = fake_sock.sent[-1]
        assert packet[:8] == bytes([0x46, 0x06, 0x04, 0x00, 0xA1, 0x01, 0x01, 0x00])
        assert struct.unpack("<H", packet[8:10])[0] == counts

    @pytest.mark.parametrize("pos", [-10.1, 10.1, 50])
    def test_set_pos_out_of_range(self, ppc, fake_sock, pos):
        """Positions outside -10..+10 mrad are refused."""
        assert ppc.set_pos(channel=1, pos=pos) is False
        assert 0x0646 not in ids_sent(fake_sock)

    def test_set_pos_needs_closed_loop(self, ppc, fake_sock):
        """Position cannot be set in open loop."""
        fake_sock.loop[2] = Ppc102Controller.OPEN_LOOP
        assert ppc.set_pos(channel=2, pos=1.0) is False
        assert 0x0646 not in ids_sent(fake_sock)

    def test_set_pos_needs_enable(self, ppc, fake_sock):
        """Position cannot be set on a disabled channel."""
        fake_sock.enable[2] = Ppc102Controller.CHAN_DISABLED
        assert ppc.set_pos(channel=2, pos=1.0) is False

    @pytest.mark.parametrize("pos", [-10.0, -3.3, 0.0, 2.5, 10.0])
    def test_pos_round_trip(self, ppc, pos):
        """What is set is what is read back (to count resolution)."""
        assert ppc.set_pos(channel=2, pos=pos) is True
        assert ppc.get_pos(channel=2) == pytest.approx(pos, abs=20 / 32767)

    def test_get_pos_open_loop(self, ppc, fake_sock):
        """Position is only read in closed loop."""
        fake_sock.loop[1] = Ppc102Controller.OPEN_LOOP
        assert ppc.get_pos(channel=1) is None
        assert 0x0647 not in ids_sent(fake_sock)

    def test_get_pos_no_reply(self, ppc, fake_sock):
        """No reply to the position request gives None."""
        real = fake_sock._handle
        fake_sock._handle = lambda msg: None if msg[0] == 0x47 else real(msg)
        assert ppc.get_pos(channel=1) is None

    def test_get_max_travel(self, ppc, fake_sock):
        """Max travel is returned in microns."""
        fake_sock.travel[1] = 0x0123
        assert ppc.get_max_travel(channel=1) == 0x0123
        assert fake_sock.sent == [bytes([0x50, 0x06, 0x01, 0x00, 0x21, 0x01])]

    def test_get_max_travel_no_reply(self, ppc, fake_sock):
        """No reply gives None."""
        fake_sock.mute = True
        assert ppc.get_max_travel(channel=1) is None

    def test_get_limits(self, ppc, fake_sock):
        """get_limits() reports (0, travel) for each enabled channel."""
        fake_sock.travel = {1: 20, 2: 30}
        assert ppc.get_limits() == {"1": (0.0, 20.0), "2": (0.0, 30.0)}

    def test_get_limits_skips_disabled(self, ppc, fake_sock):
        """Disabled channels are left out of the limits."""
        fake_sock.enable[2] = Ppc102Controller.CHAN_DISABLED
        assert set(ppc.get_limits()) == {"1"}

    def test_get_limits_skips_zero_travel(self, ppc, fake_sock):
        """A channel with no actuator travel is left out."""
        fake_sock.travel[1] = 0
        assert set(ppc.get_limits()) == {"2"}

    def test_home_stubs(self, ppc, fake_sock):
        """The mount has no home; the stubs report True without I/O."""
        assert ppc.home() is True
        assert ppc.is_homed() is True
        assert fake_sock.sent == []


# --- status ------------------------------------------------------------------

class TestStatus:
    """Status bits, status update and bit interpretation."""

    ALL_FLAGS = (1 << 0) | (1 << 10) | (1 << 29) | (1 << 31)

    def test_interpret_bit_flags_all(self, ppc):
        """Every documented bit is decoded."""
        flags = ppc._interpret_bit_flags(self.ALL_FLAGS.to_bytes(4, "little"))
        assert flags == {desc: True for desc in Ppc102Controller.bit_flags.values()}

    def test_interpret_bit_flags_none(self, ppc):
        """Undocumented bits are ignored."""
        flags = ppc._interpret_bit_flags((0xFFFFFFFF ^ self.ALL_FLAGS).to_bytes(4, "little"))
        assert not any(flags.values())

    def test_interpret_bit_flags_wrong_length(self, ppc):
        """Anything but four bytes is rejected."""
        assert ppc._interpret_bit_flags(b"\x00\x00\x00") is None
        assert ppc.get_status()[0] == -1

    def test_get_status_bits(self, ppc, fake_sock):
        """get_status_bits() decodes the 32-bit status word."""
        fake_sock.status[2] = (1 << 0) | (1 << 31)
        flags = ppc.get_status_bits(channel=2)
        assert flags["Piezo actuator connected"] is True
        assert flags["Channel enabled"] is True
        assert flags["Position control mode (closed loop)"] is False
        assert flags["Active (unit is active)"] is False

    def test_get_status_bits_short_reply(self, ppc, fake_sock):
        """A reply shorter than 12 bytes gives None."""
        fake_sock.mute = True
        assert ppc.get_status_bits(channel=1) is None

    def test_get_status_update(self, ppc, fake_sock):
        """get_status_update() returns voltage counts, mrad position and flags."""
        fake_sock.volts[1] = 1234
        fake_sock.pos[1] = 24575
        fake_sock.status[1] = 1 << 10
        voltage, pos, flags = ppc.get_status_update(channel=1)
        assert voltage == 1234
        assert pos == pytest.approx(5.0, abs=1e-3)
        assert flags["Position control mode (closed loop)"] is True
        assert fake_sock.sent == [bytes([0x60, 0x06, 0x01, 0x00, 0x21, 0x01])]

    def test_get_status_update_short_reply(self, ppc, fake_sock):
        """A reply shorter than 16 bytes gives None."""
        fake_sock.mute = True
        assert ppc.get_status_update(channel=1) is None


# --- misc commands -----------------------------------------------------------

class TestMisc:
    """Rack, digital outputs, update messages, identify, I/O settings, notch."""

    @pytest.mark.parametrize("bay, used", [(0, True), (1, True), (5, False)])
    def test_get_rack_bay_used(self, ppc, fake_sock, bay, used):
        """Bay occupancy is decoded from the reply."""
        assert ppc.get_rack_bay_used(bay=bay) is used
        assert fake_sock.sent == [bytes([0x60, 0x00, bay, 0x00, 0x11, 0x01])]

    @pytest.mark.parametrize("bay", [-1, 10])
    def test_get_rack_bay_used_out_of_range(self, ppc, fake_sock, bay):
        """Bays outside 0..9 are refused."""
        assert ppc.get_rack_bay_used(bay=bay) is False
        assert fake_sock.sent == []

    def test_get_rack_bay_used_no_reply(self, ppc, fake_sock):
        """No reply gives None."""
        fake_sock.mute = True
        assert ppc.get_rack_bay_used(bay=0) is None

    @pytest.mark.parametrize("bit, value", [(0b1111, 0x0F), (0b0000, 0x00)])
    def test_digital_outputs_round_trip(self, ppc, fake_sock, bit, value):
        """Digital outputs can be switched all on or all off and read back."""
        assert ppc._set_digital_outputs(channel=1, bit=bit) is True
        assert fake_sock.sent[-1] == bytes([0x13, 0x02, value, 0x00, 0x21, 0x01])
        assert ppc._get_digital_outputs(channel=1) == value

    @pytest.mark.parametrize("bit", [0b0001, 0b1010, 2])
    def test_digital_outputs_bad_bits(self, ppc, fake_sock, bit):
        """Only all-on or all-off is supported."""
        assert ppc._set_digital_outputs(channel=1, bit=bit) is False
        assert ppc._get_digital_outputs(channel=1, bit=bit) is None
        assert fake_sock.sent == []

    def test_get_digital_outputs_no_reply(self, ppc, fake_sock):
        """No reply gives None."""
        fake_sock.mute = True
        assert ppc._get_digital_outputs(channel=2) is None

    def test_update_msgs(self, ppc, fake_sock):
        """Start / stop update messages go to the motherboard."""
        assert ppc._hw_start_update_msgs() is True
        assert ppc._hw_stop_update_msgs() is True
        assert fake_sock.sent == [bytes([0x11, 0x00, 0x00, 0x00, 0x11, 0x01]),
                                  bytes([0x12, 0x00, 0x00, 0x00, 0x11, 0x01])]

    def test_identify(self, ppc, fake_sock):
        """identify() sends the identify message to the motherboard."""
        ppc.identify()
        assert fake_sock.sent == [bytes([0x23, 0x02, 0x01, 0x00, 0x11, 0x01]),
                                  bytes([0x23, 0x02, 0x02, 0x00, 0x11, 0x01])]

    def test_identify_offline(self, offline):
        """identify() while offline only reports an error."""
        offline.identify()
        assert offline.get_status()[0] == -1

    def test_get_iosettings(self, ppc, fake_sock):
        """The I/O settings words are decoded in order."""
        assert ppc._get_ppc_iosettings(channel=2) == {
            "channel": 1, "cntl_src": 2, "monitor_opsig": 3, "monitor_opbw": 4,
            "feedback_src": 5, "fp_brightness": 6, "reserved": 7}
        assert fake_sock.sent == [bytes([0x97, 0x06, 0x01, 0x00, 0x22, 0x01])]

    def test_get_iosettings_no_reply(self, ppc, fake_sock):
        """No reply gives None."""
        fake_sock.mute = True
        assert ppc._get_ppc_iosettings(channel=1) is None

    def test_set_notchparams_packet(self, ppc, fake_sock):
        """The notch filter packet has the documented 16-byte layout."""
        assert ppc._set_ppc_notchparams(1, 3, 100.0, 5.0, True, 250.0, 7.5, False) is True
        packet = fake_sock.sent[-1]
        assert packet[:6] == bytes([0x93, 0x06, 0x10, 0x00, 0xA1, 0x01])
        assert struct.unpack("<HHffHffH", packet[6:]) == (1, 3, 100.0, 5.0, 1,
                                                          250.0, 7.5, 2)

    @pytest.mark.parametrize("channel, filter_no", [(0, 1), (3, 1), (1, 0), (1, 4)])
    def test_set_notchparams_bad_args(self, ppc, fake_sock, channel, filter_no):
        """Channel and filter number are validated."""
        assert ppc._set_ppc_notchparams(channel, filter_no, 100.0, 5.0, True,
                                        200.0, 5.0, True) is False
        assert fake_sock.sent == []

    @pytest.mark.parametrize("channel", [1, 2])
    def test_get_notchparams(self, ppc, fake_sock, channel):
        """The notch filter reply is decoded field by field."""
        no, f1, q1, on1, f2, q2, on2 = fake_sock.notch[channel]
        assert ppc._get_ppc_notchparams(channel=channel) == {
            "filterNO": no, "filter_1fc": f1, "filter_1q": q1,
            "notch_filter1_on": on1 == 1, "filter_2fc": f2, "filter_2q": q2,
            "notch_filter2_on": on2 == 1}

    def test_get_notchparams_no_reply(self, ppc, fake_sock):
        """A missing reply is caught and gives None."""
        fake_sock.mute = True
        assert ppc._get_ppc_notchparams(channel=1) is None

    @pytest.mark.parametrize("method", ["_get_info", "_set_ppc_pidconsts",
                                        "_get_ppc_pidconsts"])
    def test_unimplemented_raise(self, ppc, fake_sock, method):
        """Unfinished messages raise rather than send half-tested packets."""
        with pytest.raises(NotImplementedError):
            getattr(ppc, method)()
        assert fake_sock.sent == []

    def test_set_eepromparams_not_implemented(self, ppc):
        """_set_ppc_eepromparams is a placeholder."""
        assert ppc._set_ppc_eepromparams(1, 0) is NotImplemented


# --- reboot check -------------------------------------------------------------

class TestRebootCheck:
    """_check_for_reboot() and the error paths that call it."""

    def test_responsive_device(self, ppc, fake_sock):
        """A device answering all three probes is reported as healthy."""
        ppc._check_for_reboot()
        assert ids_sent(fake_sock) == [0x0211, 0x0647, 0x0641]
        assert ppc.get_status() == (0, "Device responding correctly")

    def test_unresponsive_device(self, ppc, fake_sock):
        """Two or more missing replies flag the need for a power cycle."""
        fake_sock.mute = True
        ppc._check_for_reboot()
        code, message = ppc.get_status()
        assert code == -1
        assert "Power Cycle" in message

    def test_one_missing_reply_is_tolerated(self, ppc, fake_sock):
        """A single dropped reply does not trigger the warning."""
        real = fake_sock._handle
        fake_sock._handle = lambda msg: None if msg[0] == 0x47 else real(msg)
        ppc._check_for_reboot()
        assert ppc.get_status()[0] == 0

    def test_exception_triggers_reboot_check(self, ppc, fake_sock, monkeypatch):
        """An unexpected exception in a command runs the reboot check."""
        check = MagicMock()
        monkeypatch.setattr(ppc, "_check_for_reboot", check)
        monkeypatch.setattr(ppc, "_send_command", MagicMock(side_effect=RuntimeError("x")))
        assert ppc.set_enable(channel=1, enable=1) is False
        check.assert_called_once()
        assert fake_sock.sent == []
