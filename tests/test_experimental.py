import functools
import unittest
import warnings

from datasets.utils import experimental


@experimental
def dummy_function():
    return "success"


class TestExperimentalFlag(unittest.TestCase):
    def test_experimental_warning(self):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            self.assertEqual(dummy_function(), "success")
        self.assertEqual(len(w), 1)


class CallableWithoutName:
    def __call__(self, value):
        return value * 2


class TestExperimentalFlagOnCallablesWithoutName(unittest.TestCase):
    def test_experimental_callable_instance(self):
        decorated = experimental(CallableWithoutName())
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            self.assertEqual(decorated(3), 6)
        self.assertEqual(len(w), 1)
        self.assertIn("CallableWithoutName", str(w[0].message))

    def test_experimental_partial(self):
        decorated = experimental(functools.partial(lambda value: value + 1))
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            self.assertEqual(decorated(1), 2)
        self.assertEqual(len(w), 1)
