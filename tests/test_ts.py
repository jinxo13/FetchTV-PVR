import unittest

from fetchtv_pvr import ts
from tests.tsdata import MULTIPLEX_PAT, keyframe_packet, packet, pat_packet, pcr_packet, pmt_packet


class CrcTests(unittest.TestCase):
    def test_check_value(self):
        self.assertEqual(ts.crc32_mpeg(b'123456789'), 0x0376E6E7)


class AlignerTests(unittest.TestCase):
    def test_chunks_are_reassembled_into_whole_packets(self):
        data = packet(256, b'a') + packet(257, b'b') + packet(258, b'c')
        aligner = ts.PacketAligner()
        out = aligner.feed(data[:100]) + aligner.feed(data[100:400]) + aligner.feed(data[400:])
        self.assertEqual(out, data)

    def test_leading_garbage_and_a_broken_packet_are_dropped(self):
        good = packet(256, b'a') + packet(257, b'b')
        aligner = ts.PacketAligner()
        out = aligner.feed(b'\x00\x47\x01' + good + b'\x47junk' + good + packet(258))
        self.assertEqual(out, good + good + packet(258))
        self.assertGreater(aligner.dropped_bytes, 0)

    def test_reset_forgets_a_partial_packet(self):
        aligner = ts.PacketAligner()
        aligner.feed(packet(256)[:50])
        aligner.reset()
        self.assertEqual(aligner.feed(packet(257)), packet(257))


class PatTests(unittest.TestCase):
    def test_round_trip(self):
        pat = ts.Pat.parse(pat_packet(MULTIPLEX_PAT, continuity=5))
        self.assertEqual((pat.transport_stream_id, pat.version, pat.programs), (100, 3, MULTIPLEX_PAT))

    def test_invalid_sections_are_rejected(self):
        good = bytearray(pat_packet(MULTIPLEX_PAT))
        bad_crc = bytearray(good)
        bad_crc[20] ^= 0xFF
        self.assertIsNone(ts.Pat.parse(bytes(bad_crc)))
        self.assertIsNone(ts.Pat.parse(packet(0, b'\x00\x00')))  # no payload unit start
        self.assertIsNone(ts.Pat.parse(packet(17, bytes(good[4:]), start=True)))  # not the PAT PID
        self.assertIsNone(ts.Pat.parse(packet(0, b'\x00\x02', start=True)))  # not a PAT table id
        adaptation_only = bytes([0x47, 0x40, 0x00, 0x20, 183]) + b'\x00' * 183
        self.assertIsNone(ts.Pat.parse(adaptation_only))


class PatRewriterTests(unittest.TestCase):
    def test_only_the_channel_service_is_kept(self):
        video = packet(515, b'video')
        stream = pat_packet(MULTIPLEX_PAT, continuity=7) + video
        out = ts.PatRewriter(709).process(stream)
        pat = ts.Pat.parse(out[:ts.PACKET_SIZE])
        self.assertEqual(pat.programs, [(709, 263)])
        self.assertEqual((pat.transport_stream_id, pat.version), (100, 3))
        self.assertEqual(out[3] & 0x0F, 7)  # continuity counter kept
        self.assertEqual(out[ts.PACKET_SIZE:], video)

    def test_repeated_pats_reuse_the_rewrite(self):
        rewriter = ts.PatRewriter(709)
        first = rewriter.process(pat_packet(MULTIPLEX_PAT, continuity=1))
        second = rewriter.process(pat_packet(MULTIPLEX_PAT, continuity=2))
        self.assertEqual(first[4:], second[4:])
        self.assertEqual(second[3] & 0x0F, 2)

    def test_unknown_service_leaves_the_pat_alone(self):
        original = pat_packet(MULTIPLEX_PAT)
        with self.assertLogs('fetchtv_pvr.ts', 'WARNING'):
            self.assertEqual(ts.PatRewriter(999).process(original), original)

    def test_no_service_id_passes_everything(self):
        original = pat_packet(MULTIPLEX_PAT)
        self.assertEqual(ts.PatRewriter(None).process(original), original)

    def test_damaged_pat_is_replaced_by_the_last_good_one(self):
        rewriter = ts.PatRewriter(709)
        rewriter.process(pat_packet(MULTIPLEX_PAT))
        damaged = bytearray(pat_packet(MULTIPLEX_PAT, continuity=4))
        damaged[20] ^= 0xFF
        out = rewriter.process(bytes(damaged))
        self.assertEqual(ts.Pat.parse(out).programs, [(709, 263)])


class ContinuityRestamperTests(unittest.TestCase):
    def test_counters_follow_on_after_a_join(self):
        restamper = ts.ContinuityRestamper()
        before = packet(515, continuity=6) + packet(600, continuity=2) + packet(ts.NULL_PID, continuity=9)
        self.assertEqual(restamper.process(before), before)
        restamper.start_join()
        after = restamper.process(packet(515, continuity=3) + packet(515, continuity=4) + packet(700, continuity=5)
                                  + packet(600, continuity=3))
        self.assertEqual([p[3] & 0x0F for p in ts.iter_packets(after)], [7, 8, 5, 3])

    def test_packets_without_payload_keep_their_counter(self):
        restamper = ts.ContinuityRestamper()
        restamper.process(packet(515, continuity=1))
        restamper.start_join()
        adaptation_only = bytes([0x47, 0x02, 0x03, 0x2A, 183]) + b'\x00' * 183
        self.assertEqual(restamper.process(adaptation_only), adaptation_only)
        self.assertEqual(restamper.process(packet(515, continuity=9))[3] & 0x0F, 2)


class PcrTests(unittest.TestCase):
    def test_read_pcr(self):
        self.assertEqual(ts.read_pcr(pcr_packet(515, 123_456_789_012)), 123_456_789_012)
        self.assertIsNone(ts.read_pcr(packet(515, b'x')))

    def test_pcr_after_allows_for_wrapping(self):
        self.assertTrue(ts.pcr_after(200, 100))
        self.assertFalse(ts.pcr_after(100, 200))
        self.assertFalse(ts.pcr_after(100, 100))
        self.assertTrue(ts.pcr_after(5, ts.PCR_MODULUS - 5))


class PcrJoinerTests(unittest.TestCase):
    def test_next_recording_is_joined_after_the_last_pcr(self):
        joiner = ts.PcrJoiner()
        current = pcr_packet(515, 1000) + packet(515) + pcr_packet(515, 2000)
        self.assertEqual(joiner.filter(current), current)
        self.assertEqual((joiner.pcr_pid, joiner.last_pcr), (515, 2000))
        joiner.start_join()
        self.assertTrue(joiner.joining)
        overlap = pcr_packet(515, 1500) + packet(515) + pcr_packet(600, 9000)
        self.assertEqual(joiner.filter(overlap), b'')
        tail = pcr_packet(515, 2500) + packet(515, b'after')
        self.assertEqual(joiner.filter(packet(515) + tail), tail)
        self.assertFalse(joiner.joining)
        self.assertEqual(joiner.last_pcr, 2500)

    def test_join_without_any_pcr_seen_passes_everything(self):
        joiner = ts.PcrJoiner()
        joiner.start_join()
        self.assertFalse(joiner.joining)
        self.assertEqual(joiner.filter(packet(515)), packet(515))


class StreamCheckTests(unittest.TestCase):
    def test_codecs_of_the_service(self):
        check = ts.StreamCheck(709)
        check.feed(pat_packet(MULTIPLEX_PAT) + pmt_packet(263, 709, [(0x1B, 515), (0x81, 516), (0x06, 517)]))
        self.assertEqual((check.services, check.video, check.audio), ([704, 709, 710], 'H.264', ['AC-3']))
        self.assertIsNone(ts.parse_pmt(packet(263)))

    def test_single_service_without_a_service_id(self):
        check = ts.StreamCheck(None)
        check.feed(pat_packet([(0, 16), (709, 263)]) + pmt_packet(263, 709, [(0x02, 515)]))
        self.assertEqual(check.video, 'MPEG-2 video')

    def test_unknown_service_on_a_multiplex_has_no_codecs(self):
        check = ts.StreamCheck(999)
        check.feed(pat_packet(MULTIPLEX_PAT) + pmt_packet(263, 709, [(0x1B, 515)]))
        self.assertEqual((check.video, check.audio), (None, []))

    def test_continuity_errors(self):
        check = ts.StreamCheck(709)
        counters = [0, 1, 1, 2, 5, 6, 6, 6]  # one repeat is allowed; a gap and a second repeat are errors
        check.feed(b''.join(packet(515, continuity=c) for c in counters))
        self.assertEqual((check.packets, check.continuity_errors, check.errors), (8, 2, 2))

    def test_discontinuity_indicator_and_null_packets(self):
        check = ts.StreamCheck(709)
        flagged = bytearray(packet(515, continuity=9))
        flagged[3] |= 0x20  # adaptation field with the discontinuity indicator
        flagged[4:6] = bytes([1, 0x80])
        check.feed(packet(515, continuity=0) + bytes(flagged) + packet(ts.NULL_PID, continuity=3)
                   + packet(ts.NULL_PID, continuity=7))
        self.assertEqual(check.continuity_errors, 0)

    def test_transport_errors_and_scrambling(self):
        damaged = bytearray(packet(515))
        damaged[1] |= 0x80
        scrambled = bytearray(packet(516))
        scrambled[3] |= 0xC0
        check = ts.StreamCheck(709)
        check.feed(bytes(damaged) + bytes(scrambled))
        self.assertEqual((check.transport_errors, check.scrambled, check.errors), (1, 1, 1))

    def test_damaged_pmt_is_ignored(self):
        broken = bytearray(pmt_packet(263, 709, [(0x1B, 515)]))
        broken[20] ^= 0xFF
        self.assertIsNone(ts.parse_pmt(bytes(broken)))
        self.assertIsNone(ts.parse_pmt(pat_packet(MULTIPLEX_PAT)))


SERVICE_PAT = [(0, 16), (709, 263)]
STREAMS = [(0x1B, 515), (0x03, 652), (0x06, 579), (0x05, 5500), (0x0B, 5501)]


class DataStreamFilterTests(unittest.TestCase):
    def test_data_streams_leave_the_pmt_and_their_packets_are_dropped(self):
        stream = (pat_packet(SERVICE_PAT) + pmt_packet(263, 709, STREAMS, continuity=9) + packet(5500, b'app')
                  + packet(515, b'video') + packet(5501, b'carousel') + packet(652, b'audio'))
        out = ts.DataStreamFilter().process(stream)
        packets = [bytes(p) for p in ts.iter_packets(out)]
        self.assertEqual(ts.parse_pmt(packets[1]), STREAMS[:3])
        self.assertEqual(packets[1][3] & 0x0F, 9)  # continuity counter kept
        self.assertEqual(packets[2:], [packet(515, b'video'), packet(652, b'audio')])

    def test_repeated_pmts_reuse_the_rewrite(self):
        data_filter = ts.DataStreamFilter()
        first = data_filter.process(pat_packet(SERVICE_PAT) + pmt_packet(263, 709, STREAMS, continuity=1))
        again = data_filter.process(pmt_packet(263, 709, STREAMS, continuity=2))
        self.assertEqual(again[4:], first[ts.PACKET_SIZE + 4:])
        self.assertEqual(again[3] & 0x0F, 2)

    def test_nothing_to_drop_leaves_the_stream_alone(self):
        stream = pat_packet(SERVICE_PAT) + pmt_packet(263, 709, STREAMS[:3]) + packet(515)
        self.assertEqual(ts.DataStreamFilter().process(stream), stream)

    def test_the_pcr_pid_is_never_dropped(self):
        streams = [(0x05, 600), (0x1B, 515)]  # pmt_packet makes the first stream the PCR PID
        stream = pat_packet(SERVICE_PAT) + pmt_packet(263, 709, streams) + packet(600)
        self.assertEqual(ts.DataStreamFilter().process(stream), stream)

    def test_several_services_are_left_alone(self):
        stream = pat_packet(MULTIPLEX_PAT) + pmt_packet(263, 709, STREAMS) + packet(5500)
        self.assertEqual(ts.DataStreamFilter().process(stream), stream)

    def test_damaged_or_awkward_pmts_are_left_alone(self):
        data_filter = ts.DataStreamFilter()
        data_filter.process(pat_packet(SERVICE_PAT))
        damaged = bytearray(pmt_packet(263, 709, STREAMS))
        damaged[30] ^= 0xFF
        continued = bytearray(pmt_packet(263, 709, STREAMS))
        continued[4] = 1  # a pointer field: the packet starts with the end of an earlier section
        for pmt in (bytes(damaged), bytes(continued), keyframe_packet(263)):
            self.assertEqual(data_filter.process(pmt), pmt)

    def test_a_damaged_pat_keeps_the_service(self):
        data_filter = ts.DataStreamFilter()
        data_filter.process(pat_packet(SERVICE_PAT) + pmt_packet(263, 709, STREAMS))
        damaged = bytearray(pat_packet(SERVICE_PAT))
        damaged[12] ^= 0xFF
        self.assertEqual(data_filter.process(bytes(damaged) + packet(5500)), bytes(damaged))
        data_filter.process(pat_packet([(0, 16), (710, 264)]))  # another service: start again
        self.assertEqual((data_filter.pmt_pid, data_filter.dropped), (264, set()))

    def test_random_access(self):
        self.assertTrue(ts.random_access(keyframe_packet(515)))
        self.assertFalse(ts.random_access(packet(515)))
        self.assertFalse(ts.random_access(pcr_packet(515, 1000)))

    def test_video_pid(self):
        self.assertEqual(ts.video_pid(STREAMS), 515)
        self.assertIsNone(ts.video_pid([(0x03, 652)]))


if __name__ == '__main__':
    unittest.main()
