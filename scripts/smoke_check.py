"""No-network smoke checks for core parsing and similarity logic."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.twitter import parse_tweet_url
from app.resolver import parse_quest_code
from app.quality import deterministic_check


assert parse_tweet_url("https://x.com/test/status/123456").tweet_id == "123456"
assert parse_quest_code("#77") == "#77"
assert parse_quest_code("77") == "#77"
assert not deterministic_check("This is huge", []).ok
assert not deterministic_check(
    "A specific useful observation here",
    ["A specific useful observation here"],
).ok
print("Korvex Reply Bot smoke checks passed.")
