"""Test package. Importing it puts the clipper in offline mode: the model clients (Nemotron, Gemini) then refuse every
host except reserved `.invalid` names, which the tests use with a mocked urlopen. So no test can ever reach a real
provider with the real keys from .env, whatever it patches or forgets to patch."""
import os

os.environ["CLIPPER_OFFLINE"] = "1"
