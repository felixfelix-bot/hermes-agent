import unittest
from stream_boundary_probe import replay, boundary

class ProbeTests(unittest.TestCase):
    def test_boundary(self):
        self.assertEqual(boundary('{}{}'), {'bytes': 4, 'json_values': 2, 'complete': True})
    def test_identities(self):
        for mode, count in [('valid', 2), ('ids_only', 2), ('missing', 1)]:
            calls = [{'index': i if mode == 'valid' else None, 'id': str(i) if mode != 'missing' else None, 'function': {'name': 'lookup_alpha', 'arguments': '{}'}} for i in range(2)]
            result = replay(calls)
            self.assertEqual(len(result), count)
            self.assertEqual(result[0]['json_values'], 2 if mode == 'missing' else 1)

if __name__ == '__main__':
    unittest.main()
