"""python3 -m unittest tests/test_versions.py (from stage-2/): orders written from the spec text."""
import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from versions import order


def older(eco, a, b):
    return order(eco, a) < order(eco, b)


class Orders(unittest.TestCase):
    def test_plain(self):
        self.assertTrue(older('plain', '1.9.0', '1.10.0'))
        self.assertRaises(ValueError, order, 'plain', '1.0')
        self.assertRaises(ValueError, order, 'plain', '01.0.0')

    def test_wren(self):
        self.assertTrue(older('wren', '1.0.0-rc.1', '1.0.0'))
        self.assertTrue(older('wren', '1.0.0-alpha', '1.0.0-1'))      # numeric is newer than alphanumeric
        self.assertTrue(older('wren', '1.0.0-1', '1.0.0-1.0'))        # shorter prefix is older
        self.assertTrue(older('wren', '1.0.0-2', '1.0.0-10'))
        self.assertEqual(order('wren', '1.0.0+a'), order('wren', '1.0.0+b'))
        self.assertRaises(ValueError, order, 'wren', '1.0.0-01')

    def test_heron(self):
        self.assertEqual(order('heron', '1.0'), order('heron', '1.0.0'))
        self.assertTrue(older('heron', '9.0', '1!0.1'))
        chain = ['1.0.dev0', '1.0a1', '1.0b1', '1.0rc1', '1.0', '1.0.post1']
        for a, b in zip(chain, chain[1:]):
            self.assertTrue(older('heron', a, b), (a, b))
        self.assertRaises(ValueError, order, 'heron', '1.0rc01')
        self.assertRaises(ValueError, order, 'heron', '1.2.3.4.5.6')

    def test_crane(self):
        self.assertTrue(older('crane', '1.0~rc1-1', '1.0-1'))
        self.assertTrue(older('crane', '1.0-1', '1.0a-1'))
        self.assertTrue(older('crane', '1.0a', '1.0.'))
        self.assertTrue(older('crane', '1.0.', '1.0+'))
        self.assertEqual(order('crane', '1.2'), order('crane', '0:1.2-0'))
        self.assertTrue(older('crane', '9-1', '1:0-1'))
        self.assertRaises(ValueError, order, 'crane', '1234567890')

    def test_length(self):
        self.assertRaises(ValueError, order, 'crane', '1' + 'a' * 64)


if __name__ == '__main__':
    unittest.main()
