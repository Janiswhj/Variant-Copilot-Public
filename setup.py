"""Keep the two path-loaded legacy files beside the installed Python modules."""
from setuptools import setup
from setuptools.command.build_py import build_py
from pathlib import Path


class BuildPython(build_py):
    def run(self):
        super().run()
        for name in ("Full ACMG Classification Engine.py", "schema.sql.py"):
            self.copy_file(name, str(Path(self.build_lib) / name))


setup(cmdclass={"build_py": BuildPython})
