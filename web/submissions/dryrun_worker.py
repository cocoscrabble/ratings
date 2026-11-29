"""The dry run's subprocess: check and rate whatever corpus the env points at.

Run as ``python -m submissions.dryrun_worker '<json list of filenames>'`` with
``COCO_DATA_DIR`` / ``COCO_RESULTS_DIR`` / ``COCO_MILESTONE_DIR`` set to a
scratch corpus (``dryrun.py``). Imports only ``coco_ratings``, never Django.
Prints one JSON line: ``{"problems": [...], "preview": {filename: [rows]}}``.
"""

import json
import sys


def main(filenames):
    from coco_ratings.validate import check

    problems = check(build=False)
    preview = {}
    if not problems:
        from coco_ratings.pipeline import process_old_results

        try:
            db, _ = process_old_results(quiet=True)
        except Exception as ex:  # report it, whatever it is
            problems.append(f"building the ratings failed: {type(ex).__name__}: {ex}")
        else:
            for reports in db.report.values():
                for filename, r in reports.items():
                    if filename in filenames:
                        preview.setdefault(filename, []).append({
                            "player_number": r.coco_id,
                            "name": r.name,
                            "old_rating": round(r.old_rating),
                            "new_rating": round(r.new_rating),
                            "performance": r.performance,
                            "wins": r.wins,
                            "losses": r.losses,
                            "spread": r.spread,
                        })
            for rows in preview.values():
                rows.sort(key=lambda row: -row["new_rating"])
    return {"problems": problems, "preview": preview}


if __name__ == "__main__":
    print(json.dumps(main(set(json.loads(sys.argv[1])))))
