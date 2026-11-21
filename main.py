"""Entry point for Repair Broken Media Files tool."""
import argparse
import logging
import sys
import time
from pathlib import Path

import db
import scanner
import config


def _ensure_drives():
    """Attempt to (re)mount any configured network drives before the app starts.

    Silently skips if config.MAPPED_DRIVES is empty (no credentials configured).
    Failures are logged as warnings — a missing drive is reported but never
    prevents the app from launching; the user can still work with local data.
    """
    if not config.MAPPED_DRIVES:
        return
    from mount_drives import ensure_drives
    log = logging.getLogger(__name__)
    results = ensure_drives(config.MAPPED_DRIVES, logger=log, attempts=3, retry_delay=3.0)
    for r in results:
        if not r["ok"]:
            log.warning("Drive %s: not accessible — %s", r["letter"], r["message"])


def launch_gui():
    """Launch the PySide6 GUI."""
    _ensure_drives()
    from PySide6.QtWidgets import QApplication
    from app.main_window import MainWindow
    
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(True)  # Ensure app quits when window closes
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


def cli_scan(args):
    """CLI: repair scan"""
    parser = argparse.ArgumentParser(description="Scan library for corrupt files")
    parser.add_argument("--workers", type=int, default=2, help="Concurrent ffmpeg workers (default: 2)")
    parser.add_argument("--root", action="append", help="Library root to scan (repeatable)")
    parser.add_argument("--rescan", action="store_true", help="Re-scan all folders, ignoring recent scans")
    parser.add_argument("--limit", type=int, help="Limit scan to N folders (for testing)")
    parser.add_argument("--timeout", type=int, default=1800, help="Per-file ffmpeg timeout in seconds (default: 1800)")
    opts = parser.parse_args(args)
    
    _ensure_drives()

    # Get library roots
    if opts.root:
        roots = [Path(r) for r in opts.root]
    else:
        roots = config.get_library_roots()
    
    print(f"Scanning {len(roots)} library root(s) with {opts.workers} worker(s)")
    for r in roots:
        print(f"  {r}")
    
    # Refuse to run if another scanner (e.g. the GUI) is active on this DB.
    import scanlock
    if scanlock.acquire("cli") is None:
        print(f"ERROR: {scanlock.holder_description()} is already using the database.")
        print("Close the other scanner (or the GUI) before running a CLI scan.")
        sys.exit(2)
    
    # Initialize database
    conn = db.init_db()
    
    # Record run start
    run_id = db.record_run_start(conn, "scan", {
        "workers": opts.workers,
        "roots": [str(r) for r in roots],
        "rescan": opts.rescan,
        "limit": opts.limit,
    })
    
    # Progress callback
    start_time = time.time()
    def progress(current, total, folder_path, state):
        elapsed = time.time() - start_time
        rate = current / max(elapsed, 1)
        eta_sec = (total - current) / rate if rate > 0 else 0
        eta_h = eta_sec / 3600
        flag = "  ★" if state == "CORRUPT" else ""
        folder_name = Path(folder_path).name if folder_path else ""
        print(f"[{current:>5}/{total}] {state:7s}  ETA {eta_h:5.1f}h  {folder_name}{flag}", flush=True)
    
    # Run scan
    print("\nScanning...")
    stats = scanner.scan_library(
        roots=roots,
        workers=opts.workers,
        db_conn=conn,
        progress_callback=progress,
        rescan=opts.rescan,
        limit=opts.limit,
        timeout_sec=opts.timeout
    )
    
    # Record run finish
    db.record_run_finish(conn, run_id, stats)
    
    # Print summary
    elapsed = time.time() - start_time
    print(f"\n=== Scan complete in {elapsed/3600:.2f}h ===")
    print(f"  Folders total:  {stats['folders_total']}")
    print(f"  Folders done:   {stats['folders_done']}")
    print(f"  CLEAN:          {stats['clean_count']}")
    print(f"  CORRUPT:        {stats['corrupt_count']}")
    print(f"  ERROR:          {stats['error_count']}")
    print(f"  EMPTY:          {stats['empty_count']}")
    print(f"  TIMEOUT:        {stats.get('timeout_count', 0)}")
    if stats.get('missing_count'):
        print(f"  MISSING:        {stats['missing_count']}")
    print(f"\nDatabase: {config.DB_PATH}")
    
    conn.close()
    scanlock.release()


def cli_rescan_corrupt(args):
    """CLI: repair rescan-corrupt

    Re-scan folders currently flagged CORRUPT (and, optionally, other
    non-definitive states) with the current decoder. Use this to clear stale
    false positives after a classifier fix — it actually re-decodes each file
    rather than trusting the old stored verdict.
    """
    parser = argparse.ArgumentParser(
        description="Re-scan folders currently flagged CORRUPT (and optionally "
                    "TIMEOUT/ERROR/UNKNOWN) to refresh their verdict."
    )
    parser.add_argument("--workers", type=int, default=2,
                        help="Concurrent ffmpeg workers (default: 2)")
    parser.add_argument("--timeout", type=int, default=1800,
                        help="Per-file ffmpeg timeout in seconds (default: 1800)")
    parser.add_argument("--states", default="CORRUPT",
                        help="Comma-separated scan states to re-scan "
                             "(default: CORRUPT). e.g. CORRUPT,TIMEOUT,ERROR,UNKNOWN")
    parser.add_argument("--limit", type=int, help="Limit to N folders (for testing)")
    parser.add_argument("--dry-run", action="store_true",
                        help="List the folders that would be re-scanned, then exit")
    opts = parser.parse_args(args)

    states = [s.strip().upper() for s in opts.states.split(",") if s.strip()]

    conn = db.init_db()

    # Collect folders in the requested states that still exist on disk.
    targets = []
    missing = []
    for state in states:
        for r in db.get_files(conn, filter_state=state):
            p = Path(r["folder_path"])
            if p.exists():
                targets.append(p)
            else:
                missing.append(p)

    # De-dupe while preserving order.
    seen = set()
    unique_targets = []
    for p in targets:
        key = str(p)
        if key not in seen:
            seen.add(key)
            unique_targets.append(p)
    targets = unique_targets

    if opts.limit:
        targets = targets[:opts.limit]

    print(f"Re-scan states: {', '.join(states)}")
    print(f"Folders to re-scan: {len(targets)}"
          + (f"  ({len(missing)} skipped - no longer on disk)" if missing else ""))
    for p in targets:
        print(f"  {p}")

    if not targets:
        print("\nNothing to re-scan.")
        conn.close()
        return

    if opts.dry_run:
        print("\n[dry-run] No scan performed.")
        conn.close()
        return

    # Refuse to run if another scanner (e.g. the GUI) is active on this DB.
    import scanlock
    if scanlock.acquire("cli") is None:
        print(f"\nERROR: {scanlock.holder_description()} is already using the database.")
        print("Close the other scanner (or the GUI) before running a CLI re-scan.")
        conn.close()
        sys.exit(2)

    run_id = db.record_run_start(conn, "rescan-corrupt", {
        "workers": opts.workers,
        "states": states,
        "count": len(targets),
    })

    start_time = time.time()

    def progress(current, total, folder_path, state):
        folder_name = Path(folder_path).name if folder_path else ""
        flag = "  ★" if state == "CORRUPT" else ""
        print(f"[{current:>4}/{total}] {state:7s}  {folder_name}{flag}", flush=True)

    print("\nRe-scanning (rescan=True on the target folders)...")
    # Pass the explicit folder list; rescan=True so the 7-day skip never applies.
    stats = scanner.scan_library(
        roots=[],
        workers=opts.workers,
        db_conn=conn,
        progress_callback=progress,
        rescan=True,
        timeout_sec=opts.timeout,
        folders=targets,
    )

    db.record_run_finish(conn, run_id, stats)

    elapsed = time.time() - start_time
    print(f"\n=== Re-scan complete in {elapsed/60:.1f} min ===")
    print(f"  Folders done: {stats['folders_done']}")
    print(f"  CLEAN:        {stats['clean_count']}   (these were the false positives)")
    print(f"  CORRUPT:      {stats['corrupt_count']}   (confirmed still corrupt)")
    print(f"  ERROR:        {stats['error_count']}")
    print(f"  EMPTY:        {stats['empty_count']}")
    print(f"  TIMEOUT:      {stats.get('timeout_count', 0)}   (still didn't finish — raise --timeout)")
    if stats.get('missing_count'):
        print(f"  MISSING:      {stats['missing_count']}")
    conn.close()
    scanlock.release()


def cli_list(args):
    """CLI: repair list"""
    parser = argparse.ArgumentParser(description="List scanned files")
    parser.add_argument("--corrupt", action="store_true", help="Show only CORRUPT files")
    parser.add_argument("--clean", action="store_true", help="Show only CLEAN files")
    parser.add_argument("--error", action="store_true", help="Show only ERROR files")
    parser.add_argument("--empty", action="store_true", help="Show only EMPTY files")
    parser.add_argument("--queued", action="store_true", help="Show files queued for remediation")
    parser.add_argument("--sort", default="size_bytes", choices=["size_bytes", "folder_path", "last_scan_at"], 
                       help="Sort by field (default: size_bytes)")
    opts = parser.parse_args(args)
    
    # Initialize database
    conn = db.init_db()
    
    # Determine filter
    filter_state = None
    filter_remediation = None
    if opts.corrupt:
        filter_state = "CORRUPT"
    elif opts.clean:
        filter_state = "CLEAN"
    elif opts.error:
        filter_state = "ERROR"
    elif opts.empty:
        filter_state = "EMPTY"
    
    if opts.queued:
        filter_remediation = "QUEUED"
    
    # Get files
    files = db.get_files(conn, filter_state=filter_state, filter_remediation=filter_remediation, 
                        sort_by=opts.sort, order="DESC")
    
    if not files:
        print("No files found")
        conn.close()
        return
    
    # Print summary counts
    states = {}
    for f in files:
        state = f["scan_state"]
        states[state] = states.get(state, 0) + 1
    
    print("=== Summary ===")
    for state, count in sorted(states.items()):
        print(f"  {state:8s}  {count}")
    print()
    
    # Print table
    if filter_state or filter_remediation:
        print(f"{'Folder':<50} {'Size':>10} {'State':>10} {'Remediation':>12} {'Reason':<30}")
        print("-" * 120)
        for f in files:
            folder_name = Path(f["folder_path"]).name[:48]
            size_gb = f["size_bytes"] / (1024**3)
            reason = (f["stderr_tail"] or "")[:28]
            print(f"{folder_name:<50} {size_gb:>9.2f}G {f['scan_state']:>10} {f['remediation']:>12} {reason:<30}")
    
    conn.close()


def cli_queue(args):
    """CLI: repair queue"""
    parser = argparse.ArgumentParser(description="Queue files for remediation")
    parser.add_argument("--all-corrupt", action="store_true", help="Queue all CORRUPT files")
    parser.add_argument("folder", nargs="*", help="Folder name(s) to queue")
    opts = parser.parse_args(args)
    
    conn = db.init_db()
    
    if opts.all_corrupt:
        # Get all corrupt files
        files = db.get_files(conn, filter_state="CORRUPT")
        folder_paths = [f["folder_path"] for f in files]
        db.mark_queued(conn, folder_paths)
        print(f"Queued {len(folder_paths)} CORRUPT files for remediation")
    elif opts.folder:
        # Queue specific folders (partial name match)
        all_files = db.get_files(conn)
        matched = []
        for pattern in opts.folder:
            for f in all_files:
                folder_name = Path(f["folder_path"]).name
                if pattern.lower() in folder_name.lower() and f["folder_path"] not in matched:
                    matched.append(f["folder_path"])
        
        if matched:
            db.mark_queued(conn, matched)
            print(f"Queued {len(matched)} file(s):")
            for p in matched:
                print(f"  {Path(p).name}")
        else:
            print("No matching folders found")
    else:
        print("Error: specify --all-corrupt or folder name(s)")
        parser.print_help()
    
    conn.close()


def cli_remediate(args):
    """CLI: repair remediate"""
    parser = argparse.ArgumentParser(description="Execute remediation (delete + Radarr search)")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be done without doing it")
    parser.add_argument("--max", type=int, help="Max files to remediate in this batch")
    opts = parser.parse_args(args)
    
    conn = db.init_db()
    
    # Get queued files
    files = db.get_files(conn, filter_remediation="QUEUED")
    
    if not files:
        print("No files queued for remediation")
        conn.close()
        return
    
    # Limit batch if specified
    if opts.max:
        files = files[:opts.max]
    
    dry = opts.dry_run
    print(f"{'[DRY RUN] ' if dry else ''}Remediating {len(files)} file(s)...")

    from radarr import RadarrClient
    radarr = RadarrClient()

    for i, f in enumerate(files, 1):
        folder_path = f["folder_path"]
        folder_name = Path(folder_path).name

        print(f"\n[{i}/{len(files)}] {folder_name}")

        try:
            # Find movie in Radarr
            print("  Looking up in Radarr...", end=" ", flush=True)
            movie = radarr.find_movie_by_path(folder_path)

            if not movie:
                print("NOT FOUND")
                db.mark_failed(conn, folder_path, "Movie not found in Radarr")
                continue

            movie_id = movie.get("id")
            print(f"OK (id={movie_id})")

            # Delete file from disk
            del_verb = "[DRY RUN] Would delete" if dry else "Deleting from disk"
            print(f"  {del_verb}...", end=" ", flush=True)
            if not dry:
                if Path(folder_path).exists():
                    import shutil
                    shutil.rmtree(folder_path)
                    db.mark_deleted(conn, folder_path)
                print("OK")
            else:
                print("SKIP")

            # Radarr workflow
            moviefile = movie.get("movieFile", {})
            file_id = moviefile.get("id")

            if not dry:
                print("  Unmonitoring...", end=" ", flush=True)
                radarr.unmonitor(movie_id)
                print("OK")

                if file_id:
                    print("  Deleting file record...", end=" ", flush=True)
                    radarr.delete_moviefile(file_id)
                    print("OK")

                print("  Re-monitoring...", end=" ", flush=True)
                radarr.monitor(movie_id)
                print("OK")

                print("  Triggering search...", end=" ", flush=True)
                cmd_id = radarr.search(movie_id)
                db.mark_researching(conn, folder_path)
                print(f"OK (cmd {cmd_id})")
            else:
                print("  [DRY RUN] Would: unmonitor → delete file record → monitor → search")
        
        except Exception as e:
            print(f"  ERROR: {e}")
            db.mark_failed(conn, folder_path, str(e))
    
    conn.close()
    print("\nDone!")


def cli_benchmark(args):
    """CLI: repair benchmark — find optimal worker count for this PC + NAS combo.

    Scans the same set of folders multiple times at different worker counts
    and reports throughput so you can see where adding workers stops helping.

    Important: STOP all other scanning activity (GUI, other CLI scans, or other
    PCs running scans on the same NAS) before running this. Concurrent traffic
    skews the results.

    The benchmark uses a temporary isolated SQLite database so it does NOT
    touch your real `repair.db` or shared Postgres state. Locks/results from
    the benchmark are discarded when it finishes.
    """
    parser = argparse.ArgumentParser(
        description="Find the optimal --workers value for your environment.",
        epilog=(
            "STOP other scanning activity first (close the GUI, pause other "
            "PCs) so the benchmark sees the full available bandwidth."
        )
    )
    parser.add_argument("--limit", type=int, default=4,
                        help="Number of folders to scan per pass (default: 4)")
    parser.add_argument("--workers", type=str, default="1,2,4",
                        help="Comma-separated worker counts to test (default: 1,2,4)")
    parser.add_argument("--root", action="append",
                        help="Library root to scan (repeatable, defaults to all from config)")
    parser.add_argument("--max-file-gb", type=float, default=3.0,
                        help="Skip folders whose largest file exceeds this size in GB "
                             "(default: 3). Smaller files decode faster (especially for 4K HEVC, "
                             "where CPU - not network - is the bottleneck). Use 0 to disable filtering.")
    parser.add_argument("--yes", "-y", action="store_true",
                        help="Skip the interactive confirmation about other scans")
    opts = parser.parse_args(args)

    _ensure_drives()

    try:
        worker_counts = [int(w.strip()) for w in opts.workers.split(",")]
    except ValueError:
        print("ERROR: --workers must be comma-separated integers, e.g. '1,2,4,8'", file=sys.stderr)
        sys.exit(1)

    if opts.root:
        roots = [Path(r) for r in opts.root]
    else:
        roots = config.get_library_roots()

    print("=" * 70)
    print(" BENCHMARK MODE")
    print("=" * 70)
    print()
    print("This will scan the same folders multiple times to measure throughput.")
    print()

    # Discover candidates and pre-screen for size so the benchmark stays fast.
    print("Discovering candidate folders...")
    all_folders = scanner._enumerate_movie_folders(roots)
    if not all_folders:
        print("ERROR: no folders found in any library root", file=sys.stderr)
        sys.exit(1)

    # Walk folders in order, picking ones whose largest video fits the size
    # cap. We need exactly --limit folders so we keep walking until satisfied
    # or run out of candidates.
    max_bytes = int(opts.max_file_gb * (1024 ** 3)) if opts.max_file_gb > 0 else 0
    test_folders = []
    test_folder_sizes = []  # parallel list of largest-file sizes
    skipped_too_big = 0

    print(f"Selecting {opts.limit} folder(s) "
          f"{'(no size limit)' if max_bytes == 0 else f'with files <= {opts.max_file_gb:.1f} GB'}...")

    for folder in all_folders:
        if len(test_folders) >= opts.limit:
            break
        video = scanner.largest_video_in_folder(folder)
        if video is None:
            continue
        try:
            size = video.stat().st_size
        except OSError:
            continue
        if max_bytes and size > max_bytes:
            skipped_too_big += 1
            continue
        test_folders.append(folder)
        test_folder_sizes.append(size)

    if not test_folders:
        print("ERROR: no folders passed the size filter. Try --max-file-gb 0 "
              "to disable, or pick a different --root.", file=sys.stderr)
        sys.exit(1)

    if len(test_folders) < opts.limit:
        print(f"WARNING: only found {len(test_folders)} folder(s) within size cap "
              f"(wanted {opts.limit}). Skipped {skipped_too_big} oversized folder(s).")

    total_bytes = sum(test_folder_sizes)
    total_gb = total_bytes / (1024 ** 3)
    n_passes = len(worker_counts)
    total_data_gb = total_gb * n_passes

    # Rough time estimate. Two scenarios:
    #   - Network-bound (1080p H.264): ~9 sec/GB on 1 GbE (~110 MB/s)
    #   - CPU-bound (4K HEVC):         ~120 sec/GB single-threaded decode
    # We use a conservative middle estimate and present it as a range so users
    # aren't shocked if 4K HEVC files take much longer than the optimistic case.
    secs_per_gb_fast = 9.0    # network-bound (1080p)
    secs_per_gb_slow = 120.0  # CPU-bound (4K HEVC)
    # The 1-worker pass has no parallelism, so all passes contribute roughly
    # equally to total wall time when CPU-bound.
    est_secs_fast = total_gb * secs_per_gb_fast * n_passes
    est_secs_slow = total_gb * secs_per_gb_slow * (n_passes / max(1, worker_counts[-1]) + 1)
    est_min_fast = max(1, int(est_secs_fast / 60))
    est_min_slow = max(1, int(est_secs_slow / 60))

    print()
    print(f"Will benchmark with {len(test_folders)} folder(s):")
    for folder, size in zip(test_folders, test_folder_sizes):
        size_gb = size / (1024 ** 3)
        print(f"  - {folder.name}  ({size_gb:.1f} GB)")
    print()
    print(f"Total per pass: {total_gb:.1f} GB across {len(test_folders)} files")
    print(f"Number of passes: {n_passes} (worker counts: {worker_counts})")
    print(f"Total data to read: ~{total_data_gb:.0f} GB")
    print(f"Rough time estimate: ~{est_min_fast}-{est_min_slow} minutes")
    print(f"  (~{est_min_fast} min if files are 1080p H.264 [network-bound])")
    print(f"  (~{est_min_slow} min if files are 4K HEVC [CPU-bound, slower decode])")
    print()
    print("BEFORE STARTING, please stop these to avoid skewing results:")
    print("  - Close the Repair Broken Media Files GUI on THIS PC")
    print("  - Stop any other scans running on this PC")
    print("  - Stop scans on OTHER PCs that share this NAS / Postgres backend")
    print("  - Avoid heavy network usage (large downloads, streaming, etc.)")
    print()
    print("The benchmark uses a temporary isolated SQLite database, so your")
    print("real repair.db / Postgres data is NOT touched.")
    print()

    if not opts.yes:
        try:
            answer = input("Ready to start? [y/N]: ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print("Aborted.")
            return
    print()

    # Use a temporary isolated SQLite DB so we don't pollute real state.
    # We patch db.DB_PATH and force sqlite backend for the duration.
    import tempfile
    tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp_db.close()
    tmp_path = Path(tmp_db.name)

    original_db_path = db.DB_PATH
    original_backend = db.DB_BACKEND

    try:
        db.DB_PATH = tmp_path
        db.DB_BACKEND = "sqlite"

        results = []
        for wc in worker_counts:
            # Reset the temp DB between passes so each pass starts clean
            if tmp_path.exists():
                tmp_path.unlink()

            print(f"=== Pass with {wc} worker(s) ===")
            conn = db.init_db()
            pass_start = time.time()

            # Per-file progress so users see what's happening in real time
            # (and can Ctrl+C if 4K HEVC is making things slow).
            def _bench_progress(current, total, folder_path, state):
                if not folder_path or state == "discovery":
                    return
                folder_name = Path(folder_path).name
                pass_elapsed = time.time() - pass_start
                print(f"  [{current}/{total}] {state:7s}  ({pass_elapsed:5.1f}s elapsed)  {folder_name}",
                      flush=True)

            stats = scanner.scan_library(
                roots=roots,
                workers=wc,
                db_conn=conn,
                progress_callback=_bench_progress,
                rescan=True,  # always rescan for fair benchmark
                folders=test_folders,  # use exactly our pre-screened list
            )
            elapsed = time.time() - pass_start
            conn.close()

            files_done = stats.get("folders_done", 0)
            rate = files_done / elapsed if elapsed > 0 else 0
            results.append({
                "workers": wc,
                "elapsed": elapsed,
                "files_done": files_done,
                "rate": rate,
            })
            files_per_hour = rate * 3600
            print(f"  {files_done} files in {elapsed:.1f}s "
                  f"= {rate:.4f} files/sec ({files_per_hour:.1f} files/hour)")
            print()
    finally:
        # Restore original settings and clean up the temp DB
        db.DB_PATH = original_db_path
        db.DB_BACKEND = original_backend
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass

    # Summary table
    print("=" * 60)
    print("BENCHMARK SUMMARY")
    print("=" * 60)
    print(f"{'Workers':>8}  {'Files':>6}  {'Time(s)':>9}  {'Files/sec':>10}  {'Files/hr':>9}  {'Speedup':>8}")
    print("-" * 70)
    baseline_rate = results[0]["rate"] if results else 1.0
    if baseline_rate <= 0:
        baseline_rate = 1.0
    for r in results:
        speedup = r["rate"] / baseline_rate if baseline_rate > 0 else 0
        files_per_hour = r["rate"] * 3600
        print(
            f"{r['workers']:>8}  {r['files_done']:>6}  "
            f"{r['elapsed']:>9.1f}  {r['rate']:>10.4f}  {files_per_hour:>9.1f}  {speedup:>7.2f}x"
        )
    print()

    # Recommend
    if len(results) >= 2:
        best = max(results, key=lambda r: r["rate"])
        best_per_hour = best["rate"] * 3600
        print(f"Best throughput: {best['workers']} workers ({best['rate']:.4f} files/sec, {best_per_hour:.1f} files/hour)")
        # Also identify diminishing returns
        for i in range(1, len(results)):
            prev = results[i - 1]
            cur = results[i]
            if prev["rate"] > 0:
                gain = (cur["rate"] / prev["rate"]) - 1.0
                marker = "  ← good gain" if gain > 0.20 else ("  ← diminishing returns" if gain < 0.10 else "")
                print(f"  {prev['workers']} -> {cur['workers']} workers: {gain*100:+5.1f}%{marker}")
        print()
        print("Recommended: use the lowest worker count that gives you most of the speedup.")
        print("Adding more workers past that wastes CPU/network without scanning faster.")


def main():
    """Parse args and route to GUI or CLI."""
    if len(sys.argv) == 1:
        # No args -> launch GUI
        launch_gui()
    else:
        # CLI subcommands
        cmd = sys.argv[1]
        if cmd in ("--version", "-V", "version"):
            print(f"Repair Broken Media Files v{config.APP_VERSION}")
            return
        if cmd == "scan":
            cli_scan(sys.argv[2:])
        elif cmd == "rescan-corrupt":
            cli_rescan_corrupt(sys.argv[2:])
        elif cmd == "list":
            cli_list(sys.argv[2:])
        elif cmd == "queue":
            cli_queue(sys.argv[2:])
        elif cmd == "remediate":
            cli_remediate(sys.argv[2:])
        elif cmd == "benchmark":
            cli_benchmark(sys.argv[2:])
        else:
            print(f"Unknown command: {cmd}")
            print("Usage: repair [scan|rescan-corrupt|list|queue|remediate|benchmark|version]")
            print("       repair    (no args to launch GUI)")
            sys.exit(1)


if __name__ == "__main__":
    main()
