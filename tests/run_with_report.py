"""Run unittest files and write a JUnit XML report: run_with_report.py REPORT FILE..."""
import sys
import unittest
import xml.etree.ElementTree as ElementTree
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.outcomes = {}

    def startTest(self, test):
        super().startTest(test)
        self.outcomes[test.id()] = None

    def _record(self, test, outcome):
        self.outcomes[getattr(test, "test_case", test).id()] = outcome

    def addError(self, test, err):
        super().addError(test, err)
        self._record(test, "error")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._record(test, "failure")

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._record(test, "skipped")

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._record(test, "skipped")

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._record(test, "failure")

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self._record(test, "failure")


def main(report, *files):
    sys.path.insert(0, str(ROOT))
    names = [".".join(Path(file).with_suffix("").parts) for file in files]
    suite = unittest.defaultTestLoader.loadTestsFromNames(names)
    result = unittest.TextTestRunner(resultclass=Result, verbosity=2).run(suite)
    document = ElementTree.Element("testsuite", name="unittest")
    for name, outcome in result.outcomes.items():
        case = ElementTree.SubElement(document, "testcase", name=name)
        if outcome:
            ElementTree.SubElement(case, outcome)
    target = ROOT / report
    target.parent.mkdir(parents=True, exist_ok=True)
    ElementTree.ElementTree(document).write(target, encoding="utf-8")
    return 0 if result.wasSuccessful() and result.testsRun else 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
