"""Analyzer behavior for bounded collector logs."""

from scripts.analyze_daemon_logs import LogAnalyzer


def _write(path, text):
    path.write_bytes(text.encode("utf-8", "surrogateescape") if isinstance(text, str) else text)


def _line(stamp, level, message):
    return f"{stamp} - gnmi_daemon - {level} - {message}\n"


def test_collection_summaries_are_not_write_gaps(tmp_path):
    log = tmp_path / "device_1.log"
    log.write_text(
        _line("2026-11-18 00:00:00,000", "INFO", "Collection summary received=1 stored=1 age=1.0s write_failures=0")
        + _line("2026-11-18 00:05:00,000", "INFO", "Collection summary received=2 stored=2 age=1.0s write_failures=0")
    )
    report = LogAnalyzer(str(log)).analyze_storage_updates()
    LogAnalyzer(str(log)).parse_log_file()
    analyzer = LogAnalyzer(str(log))
    analyzer.parse_log_file()
    report = analyzer.analyze_storage_updates()
    assert report["gaps_detected"] == 0
    assert report["interval_stats_available"] is False


def test_debug_writes_support_intervals_and_restarts_reset_them(tmp_path):
    log = tmp_path / "device_1.log"
    log.write_text(
        _line("2026-11-18 00:00:00,000", "DEBUG", "Storage updated (samples: 1, writes: 1, instances: 1, write_interval: 10.0s, write_time: 1.0ms)")
        + _line("2026-11-18 00:00:10,000", "DEBUG", "Storage updated (samples: 2, writes: 2, instances: 1, write_interval: 10.0s, write_time: 1.0ms)")
        + _line("2026-11-18 00:00:40,000", "INFO", "Daemon starting for device 1")
        + _line("2026-11-18 00:00:50,000", "DEBUG", "Storage updated (samples: 1, writes: 1, instances: 1, write_interval: 10.0s, write_time: 1.0ms)")
        + _line("2026-11-18 00:01:00,000", "DEBUG", "Storage updated (samples: 2, writes: 2, instances: 1, write_interval: 10.0s, write_time: 1.0ms)")
    )
    analyzer = LogAnalyzer(str(log))
    analyzer.parse_log_file()
    report = analyzer.analyze_storage_updates()
    assert report["interval_stats_available"] is True
    assert report["gaps_detected"] == 0
    assert 10 in [round(value) for value in report["gap_durations"]] or report["max_interval"] <= 20


def test_loss_marker_marks_coverage_partial_and_binary_lines_do_not_raise(tmp_path):
    log = tmp_path / "device_1.log"
    text = (
        _line("2026-11-18 00:00:00,000", "DEBUG", "Storage updated (samples: 1, writes: 1, instances: 1, write_interval: 10.0s, write_time: 1.0ms)")
        + _line("2026-11-18 00:00:10,000", "INFO", "Log sink dropped 12 bytes")
        + "not a log line\nTraceback (most recent call last):\n"
    ).encode("utf-8") + b"\xff\xfe broken\n"
    log.write_bytes(text)
    analyzer = LogAnalyzer(str(log))
    analyzer.parse_log_file()
    report = analyzer.analyze_storage_updates()
    assert report["coverage"] == "partial"
