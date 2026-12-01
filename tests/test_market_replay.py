"""Deterministic offline market replay on the supplied snapshot."""
import csv
import json
import sys
import tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
import rebuild_market as R


def test_market_replay_from_single_table():
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp)
        report = R.replay(output_dir=path)
        assert report['market_unique_place_ids'] == 945
        assert report['rating_bands'] == {'4_or_above': 840, 'below_4': 93, 'unknown': 12}
        assert report['optimized_complete_leads'] == 51
        assert report['no_longer_complete_domains'] == ['clarkoralsurgery.com']
        assert report['paid_api_calls'] == 0
        for name in ['final_leads.csv','incomplete_leads.csv','competitor_matches.csv','market_decisions.csv']:
            assert (path / name).read_bytes() == (R.D / name).read_bytes()
        with (path / 'final_leads.csv').open(newline='') as f:
            rows = list(csv.DictReader(f))
        assert len({r['domain'] for r in rows}) == 51
        assert sum(len(r['bad_reviews'].splitlines()) for r in rows) == 244
        assert all(float(r['google_rating']) < 4 for r in rows)

if __name__ == '__main__':
    test_market_replay_from_single_table()
    print('ok market replay')
