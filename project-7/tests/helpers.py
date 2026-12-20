"""Test helpers: fake boto3/botocore so modules import with no AWS SDK, credentials or network."""
import importlib.util, os, sys, types
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


class ClientError(Exception):
    def __init__(self, error_response, operation_name="Op"):
        super().__init__(str(error_response))
        self.response = error_response
        self.operation_name = operation_name


def client_error(code):
    return ClientError({"Error": {"Code": code, "Message": code}})


def install_stubs():
    boto3 = mock.MagicMock(name="boto3")
    botocore = types.ModuleType("botocore")
    exceptions = types.ModuleType("botocore.exceptions")
    config = types.ModuleType("botocore.config")
    exceptions.ClientError = ClientError
    config.Config = mock.MagicMock(name="Config")
    botocore.exceptions, botocore.config = exceptions, config
    sys.modules.update({"boto3": boto3, "botocore": botocore,
                        "botocore.exceptions": exceptions, "botocore.config": config})


def load(name, relpath, env):
    install_stubs()
    os.environ.update(env)
    sys.path.insert(0, str((ROOT / relpath).parent))
    try:
        spec = importlib.util.spec_from_file_location(name, ROOT / relpath)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        sys.path.pop(0)
    return mod
