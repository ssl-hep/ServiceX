"""EWKit's EWRun.py, for a config that came with a ServiceX request.

EWRun.py takes either --analysis, and reads that analysis's config in the image, or
--text-config, and then doesn't know the analysis. EWRunScript changes the config of some
analyses by their name, so this gives it both.
"""

import sys

from AnaAlgorithm.Logging import logging
from EWKit.EWRunScript import EWRunScript


class ServiceXRunScript(EWRunScript):
    hooks_called = False

    def setup(self):
        super().setup()
        # Older releases, such as 25.2.74, don't call the methods with which EWRunScript
        # changes the config. They would run, and give other results, with no error.
        if not self.hooks_called:
            sys.exit("ERROR: this image's AnalysisBase is too old for EWKit")

    def modifyParserArguments(self):
        self.hooks_called = True
        analysis = self.args.analysis
        self.args.analysis = None  # or it replaces --text-config
        super().modifyParserArguments()
        self.args.analysis = analysis


if __name__ == "__main__":
    script = ServiceXRunScript()
    script.logger.setLevel(logging.INFO)
    script.run()
