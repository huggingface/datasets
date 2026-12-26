import unittest
import warnings

from datasets.utils import experimental


@experimental
def dummy_function():
    return "success"


class CallableWithoutName:
    def __call__(self):
        return "success"


class TestExperimentalFlag(unittest.TestCase):
    def test_experimental_warning(self):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            self.assertEqual(dummy_function(), "success")
        self.assertEqual(len(w), 1)

    def test_callable_without_name(self):
        decorated_callable = experimental(CallableWithoutName())
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            self.assertEqual(decorated_callable(), "success")
        self.assertEqual(len(w), 1)
        self.assertIn("'CallableWithoutName' is experimental", str(w[0].message))
