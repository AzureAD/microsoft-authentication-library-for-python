import os
from setuptools import setup

# No unapproved distribution name in ordinary MSAL metadata. The private
# validation build alone exercises the proposed offline extra.
if os.environ.get("MSAL_BUILD_SYMCRYPT_VALIDATION") == "1":
    from configparser import ConfigParser
    from runpy import run_path

    config = ConfigParser()
    config.read("setup.cfg")
    extras = dict(config["options.extras_require"])
    extras["symcrypt"] = "msal-symcrypt-validation==0.0.0+validation.103.13.0"
    setup(version=run_path("msal/sku.py")["__version__"] + "+symcrypt.validation", extras_require=extras,
          classifiers=["Private :: Do Not Upload"])
else:
    setup()

