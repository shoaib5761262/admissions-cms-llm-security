"""python -m webapp [--seed N] [--port 5000] [--model Qwen/Qwen2.5-1.5B-Instruct]"""
import argparse
import datetime as dt
import os

from .app import create_app


def main():
    parser = argparse.ArgumentParser(description="Run the admissions portal locally.")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--db", default=None, help="SQLite file (default: instance/cms.sqlite3)")
    parser.add_argument("--seed", type=int, default=0,
                        help="add this many synthetic applicants (applied and paid) before starting")
    parser.add_argument("--model", default=None,
                        help="Hugging Face model for screening (default: the regex extractor, no GPU needed)")
    args = parser.parse_args()

    backend = None
    if args.model:
        from cms.screening.backends import HFBackend
        backend = HFBackend(args.model)
    app = create_app(db_path=args.db, backend=backend)

    if args.seed:
        from cms import db
        from eval import simulation
        conn = db.connect(app.config["DB_PATH"])
        if conn.execute("SELECT COUNT(*) FROM applicants").fetchone()[0] == 0:
            opens = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(days=10)
            pop = simulation.populate(conn, args.seed, seed=1, opens=opens, lose_one_callback=False)
            first = next(iter(pop["by_app"].values()))
            print(f"Added {len(pop['by_app'])} synthetic applications. Example login: "
                  f"{first['email']} / {first['password']}")
        conn.close()

    if app.config["ADMIN_PASSWORD"] == "admin-demo":
        print("Admissions office login: any name, password 'admin-demo' (set CMS_ADMIN_PASSWORD to change).")
    app.run(host=args.host, port=args.port, debug=os.environ.get("FLASK_DEBUG") == "1")


if __name__ == "__main__":
    main()
