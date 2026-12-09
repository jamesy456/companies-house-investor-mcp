# Shim for old tools. The real metadata is in pyproject.toml (setuptools 61 or newer reads it).
# setup.cfg repeats only the fields an old setuptools needs, so it does not install as "UNKNOWN 0.0.0".
from setuptools import setup

setup()
