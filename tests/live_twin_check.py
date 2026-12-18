"""Manual real-network smoke (SP_NET=1): KartaView photos near Alsancak + optional local Ollama; not part of CI."""
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "spatialpulse_qgis"))
import twin  # noqa: E402

if os.environ.get("SP_NET") != "1":
    sys.exit("set SP_NET=1")
try:
    ph = twin.kartaview_nearby(38.4330, 27.1420)
    print("KartaView photos:", len(ph), ph[:1])
except twin.FetchError as exc:
    print("KartaView unavailable:", exc)
try:
    print("Ollama vision model:", twin.ollama_model())
except twin.FetchError as exc:
    print("Ollama:", exc)
