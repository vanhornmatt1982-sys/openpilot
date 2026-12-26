import unittest
from collections import deque
from types import SimpleNamespace as Obj

from openpilot.selfdrive.ui.bp.lib.lightning_energy import (
  ENERGY, LIGHTNING, MAX_AGE_NS, MAX_BATCHES, SOC, EnergyStream, LightningEnergy, Reading, decode_energy, decode_percent,
)

START = 65_000_000_000
MID = bytes.fromhex("00 00 00 51 EF 00 00 00")
PCT = bytes.fromhex("01 00 00 00 00 00 64 00")


def event(*frames, valid=True, t=START):
  return Obj(logMonoTime=t, valid=valid, can=frames)


def frame(data=MID, address=ENERGY, src=0):
  return Obj(src=src, address=address, dat=data)


class IPC:
  def __init__(self):
    self.queue = deque()
    self.connects = []
    self.bad = False

  def sub_sock(self, topic, conflate):
    self.connects.append((topic, conflate))
    return object()

  def recv_one_or_none(self, sock):
    if self.bad:
      raise RuntimeError("offline")
    return self.queue.popleft() if self.queue else None


class Bus(dict):
  def __init__(self):
    super().__init__(carState=Obj(canValid=True), carParams=Obj(carFingerprint=LIGHTNING))
    self.alive = {"carState": True}
    self.valid = {"carState": True, "carParams": True}
    self.recv_frame = {"carState": 45, "carParams": 44}


class TestEnergy(unittest.TestCase):
  def test_examples(self):
    self.assertEqual(decode_energy(MID), 1310)
    self.assertEqual(decode_energy(bytes.fromhex("00 00 00 A3 C0 00 00 00")), 2620)
    self.assertEqual(decode_energy(bytes.fromhex("10 00 00 00 00 00 00 00")), 0)
    self.assertEqual(Reading(1310, 100).kwh_text, "65.5")
    self.assertEqual(Reading(2620, 200).kwh_text, "131.0")
    self.assertEqual(Reading(1).kwh_text, "0.1")
    self.assertEqual(Reading(0).kwh_text, "0.0")
    self.assertEqual(Reading().kwh_text, "--")

  def test_all_energy_codes_and_neighbor_bits(self):
    for code in range(4096):
      for low in (0, 1, 7, 15):
        data = b'\x04\x03\x02' + (code * 16 + low).to_bytes(2, "big") + b'\x09\x08\x07'
        self.assertEqual(decode_energy(data), code if code <= 3000 else None)

  def test_invalid_and_missing(self):
    for data in (MID[:5], MID + b'x', b'', bytes(8), b'\xff'*8, bytes.fromhex("01 00 00 FF E0 00 00 00")):
      self.assertIsNone(decode_energy(data))
    for data in (PCT[:6], PCT + b'x', bytes(8), b'\xff'*8):
      self.assertIsNone(decode_percent(data))
    self.assertEqual(Reading().soc_text, "--%")
    self.assertEqual(Reading(0, 0).soc_text, "0%")

  def test_wrong_bus_and_address(self):
    stream = EnergyStream()
    stream.ingest(event(frame(src=1), frame(src=128), frame(address=0x457)), START)
    self.assertEqual(stream.read(START), Reading())

  def test_independent_timeout(self):
    stream = EnergyStream()
    stream.ingest(event(frame()), START)
    stream.ingest(event(frame(PCT, SOC), t=START+5), START+5)
    self.assertEqual(stream.read(START + MAX_AGE_NS), Reading(1310, 100))
    self.assertEqual(stream.read(START + MAX_AGE_NS + 1), Reading(None, 100))
    self.assertEqual(stream.read(START + MAX_AGE_NS + 6), Reading())

  def test_rejected_timestamps(self):
    stream = EnergyStream()
    for stamp in (0, START+1, START-MAX_AGE_NS-1):
      stream.ingest(event(frame(), t=stamp), START)
    self.assertEqual(stream.read(START), Reading())
    stream.ingest(event(frame()), START)
    stream.ingest(event(frame(bytes(8)), t=START-1), START)
    self.assertEqual(stream.read(START), Reading(1310))

  def test_default_zero_requires_corroboration(self):
    stream = EnergyStream()
    empty = bytes.fromhex("01 00 00 00 00 00 00 00")
    stream.ingest(event(frame(empty)), START)
    self.assertIsNone(stream.read(START).energy)
    stream.ingest(event(frame(PCT, SOC)), START)
    self.assertIsNone(stream.read(START).energy)
    stream.ingest(event(frame(empty, SOC)), START)
    self.assertEqual(stream.read(START), Reading(0, 0))

  def test_invalid_packets_clear(self):
    stream = EnergyStream()
    stream.ingest(event(frame(), frame(PCT, SOC)), START)
    stream.ingest(event(frame(bytes(8))), START)
    self.assertEqual(stream.read(START), Reading(None, 100))
    stream.ingest(event(frame(), valid=False), START)
    self.assertEqual(stream.read(START), Reading())


class TestSubscription(unittest.TestCase):
  def setUp(self):
    self.ipc = IPC()
    self.state = Obj(sm=Bus(), started=True, started_frame=41, CP=Obj(carFingerprint=LIGHTNING))
    self.now = START
    self.reader = LightningEnergy(self.ipc, lambda: self.now)
    self.ipc.queue.append(event(frame(), frame(PCT, SOC)))

  def test_gates(self):
    self.assertIsNone(self.reader.poll(self.state, False))
    self.state.started = False
    self.assertIsNone(self.reader.poll(self.state, True))
    self.state.started = True
    self.state.CP.carFingerprint = "FORD_F_150_MK14"
    self.assertIsNone(self.reader.poll(self.state, True))
    self.assertFalse(self.ipc.connects)

  def test_confirm_live_model(self):
    self.state.sm["carParams"].carFingerprint = "FORD_MUSTANG_MACH_E_MK1"
    self.assertEqual(self.reader.poll(self.state, True), Reading())
    self.state.sm["carParams"].carFingerprint = LIGHTNING
    self.state.sm.recv_frame["carParams"] = 40
    self.assertEqual(self.reader.poll(self.state, True), Reading())
    self.assertFalse(self.ipc.connects)

  def test_live_then_expired(self):
    self.assertEqual(self.reader.poll(self.state, True), Reading(1310, 100))
    self.assertEqual(self.ipc.connects, [("can", False)])
    self.now += MAX_AGE_NS + 1
    self.assertEqual(self.reader.poll(self.state, True), Reading())

  def test_reset_between_sessions(self):
    self.assertEqual(self.reader.poll(self.state, True), Reading(1310, 100))
    self.state.started_frame += 1
    self.assertEqual(self.reader.poll(self.state, True), Reading())

  def test_car_validity(self):
    self.reader.poll(self.state, True)
    self.state.sm["carState"].canValid = False
    self.assertEqual(self.reader.poll(self.state, True), Reading())
    self.state.sm["carState"].canValid = True
    self.assertEqual(self.reader.poll(self.state, True), Reading())
    self.state.sm.alive["carState"] = False
    self.ipc.queue.append(event(frame()))
    self.assertEqual(self.reader.poll(self.state, True), Reading())

  def test_bounded_receive(self):
    self.ipc.queue.extend([event()] * (MAX_BATCHES+3))
    self.reader.poll(self.state, True)
    self.assertEqual(len(self.ipc.queue), 4)

  def test_ipc_failure(self):
    self.ipc.bad = True
    self.assertEqual(self.reader.poll(self.state, True), Reading())
    self.ipc.bad = False
    self.assertEqual(self.reader.poll(self.state, True), Reading())
    self.now += 1_000_000_000
    self.assertEqual(self.reader.poll(self.state, True), Reading(1310, 100))
