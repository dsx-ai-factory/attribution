# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from attribution_blueprint.connectors.execution_contexts.slurm import (
    SlurmExecutionContextAdapter,
)
from attribution_blueprint.connectors.execution_contexts.slurm.connector import _expand_nodelist

FIXTURE = Path(__file__).parent.parent.parent.parent / "fixtures" / "sacct_output.txt"


def _mock_sacct(mocker, stdout: str):
    completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout.encode(), stderr=b"")
    return mocker.patch("subprocess.run", return_value=completed)


def test_parses_fixture(mocker):
    _mock_sacct(mocker, FIXTURE.read_text())
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["1001", "1002", "1003", "1004", "2001"])

    # 4 single-attempt parent_job_ids + 2001 attempt 1 (head + .0) + 2001
    # attempt 2 (head + .0 + .1) = 9. `.batch` and `.extern` rows are filtered.
    assert len(contexts) == 9

    c0 = contexts[0]
    assert c0["job_id"] == "1001"
    assert c0["workload_type"] == "slurm"
    assert c0["scheduler"] == "slurm"
    assert c0["sluid"] == "sluid-aaaa-1001"
    assert c0["id"] == "sluid-aaaa-1001"
    assert c0["nodes"] == ["node005"]
    assert c0["state"] == "COMPLETED"
    assert c0["start_time"] == datetime(2026, 5, 1, 12, 0, 0).astimezone()
    assert c0["end_time"] == datetime(2026, 5, 1, 12, 30, 0).astimezone()
    assert c0["start_time"].tzinfo is not None
    assert c0["time_limit"] == 60
    assert c0["alloc_tres"] == "cpu=8,mem=32G,gres/gpu=1"
    assert c0["std_out"] == "/home/u/out-1001.log"
    assert c0["std_err"] == "/home/u/err-1001.log"
    assert "failed_node" not in c0
    assert "cancelled_by" not in c0
    assert "attempt_ordinal" not in c0  # single-attempt parent_job_ids are unstamped

    c1 = contexts[1]
    assert c1["nodes"] == ["node001", "node002", "node003"]
    assert c1["failed_node"] == "node002"
    assert c1["state"] == "FAILED"

    c2 = contexts[2]
    assert c2["state"] == "CANCELLED"
    assert c2["cancelled_by"] == "54321"
    assert c2["nodes"] == ["node001", "node002", "other5", "other6"]


@pytest.mark.parametrize(
    ("nodelist", "job_ids"),
    [
        (None, ["1001", "1002", "1003", "1004", "2001", "2001.0", "2001", "2001.0", "2001.1", "9105"]),
        (["node005"], ["1001", "1004", "9105"]),
    ],
    ids=["all-nodes", "nodelist-without-the-unreadable-rows-node"],
)
def test_unreadable_sacct_rows_mark_discovery_incomplete_and_keep_the_readable_rows(
    mocker, captured_logs, nodelist, job_ids
):
    # No line completes a short row: 9100 has no `|` and comes first, 9101 has 12 fields and a full
    # row on each side, and 9106 has a newline in StdOut and a `|` in JobName, so its second line would make 16 fields.
    # 9102 has a Start and 9103 an End that are not ISO 8601, and neither has its other time, so neither is skipped
    # like a pending job. 9104 has no SLUID, and its JobName goes on after a newline with text and 14 `|`, read as a
    # row with no Start or End whose JobID does not start with a digit. The step 9104.interactive has no SLUID and
    # times that are not ISO 8601, and is skipped before either is checked.
    unreadable_rows = (
        "9100\n"
        "9102|9102|sluid-9102|SUSPENDED|Ystday 15:00|Unknown|node001||60|cpu=8|/o|/e|alice||train\n"
        "9103|9103|sluid-9103|CANCELLED|None|15:30:00|node001||60|cpu=8|/o|/e|alice||train\n"
        "9104|9104||COMPLETED|2026-05-01T15:00:00|2026-05-01T15:30:00|node001||60|cpu=8|/o|/e|alice||train\n"
        f"notes{'|' * 14}\n"
        "9104.interactive|9104.interactive||COMPLETED|Ystday 15:00|Ystday 15:30|node001||60|cpu=8|||alice||interactive\n"
    )
    short_row = "9101|9101|sluid-9101|COMPLETED|2026-05-01T15:00:00|2026-05-01T15:30:00|node001||60|cpu=8|/o|/e\n"
    # 9105 is RUNNING with End Unknown, so it is read, and its JobName stays as it is.
    running_row = "9105|9105|sluid-9105|RUNNING|2026-05-01T15:00:00|Unknown|node005||60|cpu=8|||alice||train\n"
    split_row = "9106|9106|sluid-9106|COMPLETED|2026-05-01T15:00:00|2026-05-01T15:30:00|node001||60|cpu=8|/o\nut|/e|alice||a|b\n"
    mocker.patch("pwd.getpwuid", return_value=mocker.Mock(pw_name="example-user"))
    _mock_sacct(mocker, unreadable_rows + FIXTURE.read_text() + short_row + running_row + split_row)
    adapter = SlurmExecutionContextAdapter()

    with captured_logs("WARNING") as logged:
        contexts = adapter.discover_by_time_range(datetime(2026, 5, 1), datetime(2026, 5, 3), nodelist=nodelist)

    assert [c["job_id"] for c in contexts] == job_ids
    assert contexts[-1]["name"] == "train"
    assert adapter.discovery_incomplete is True
    assert logged == [
        "sacct: skipped 8 row(s) that could not be read: 4 with fewer than 15 fields, "
        "2 with a Start or End that cannot be parsed, 1 with no SLUID (needs Slurm 25.11 or later), "
        "1 with a JobID that does not start with a digit\n"
    ]


@pytest.mark.parametrize(
    ("std_out", "std_err", "name"),
    [
        pytest.param("/o", "/e", "train\n", id="newline-ending-the-last-field-job-name"),
        pytest.param("/o\nut", "/e\nrr", "train", id="two-newlines-in-std-out-and-std-err"),
        pytest.param("/o\n \nut", "/e", "train", id="a-blank-line-in-std-out-path"),
        pytest.param("/o\rut", "/e\r\nrr", "tr\rain\r\nv2", id="carriage-returns-in-std-out-std-err-and-job-name"),
        pytest.param("/o", "/e", "train\n9201", id="a-line-with-no-pipe-after-a-full-row-even-a-job-id"),
    ],
)
def test_a_sacct_row_split_by_newlines_in_its_fields_is_read_whole(tmp_path, std_out, std_err, name):
    rows = tmp_path / "rows"
    rows.write_text(
        f"9200|9200|sluid-9200|COMPLETED|2026-05-01|2026-05-02|node001||60|cpu=8|{std_out}|{std_err}|alice||{name}\n"
    )
    sacct = tmp_path / "sacct"
    sacct.write_text(f"#!/bin/sh\ncat '{rows}'\n")
    sacct.chmod(0o755)
    adapter = SlurmExecutionContextAdapter(sacct_path=str(sacct))

    [context] = adapter.discover_by_ids(["9200"])

    assert (context["std_out"], context["std_err"], context["name"]) == (std_out, std_err, name)
    assert adapter.discovery_incomplete is False


@pytest.mark.parametrize(
    ("later_job_name_lines", "warning"),
    [
        pytest.param(
            "metrics|stage",
            "sacct: skipped 1 row(s) that could not be read: 1 with fewer than 15 fields\n",
            id="a-line-of-2-fields",
        ),
        pytest.param(
            f"metrics{'|' * 9}\nstage",
            "sacct: skipped 2 row(s) that could not be read: 2 with fewer than 15 fields\n",
            id="a-line-of-10-fields-then-a-line-with-no-pipe",
        ),
        pytest.param(
            "7 runs|a|b|c|d|e|f|g|h|i|j|k|l|m|n",
            "sacct: skipped 1 row(s) that could not be read: 1 with a Start or End that cannot be parsed\n",
            id="a-line-of-15-fields-that-starts-with-a-digit",
        ),
    ],
)
def test_each_job_name_line_that_cannot_be_read_is_skipped_as_a_row_and_the_split_row_after_it_is_read_whole(
    mocker, captured_logs, later_job_name_lines, warning
):
    # A later line of 9300's JobName holds a `|` and starts a row, and the line after it starts a row too. 9301 has a
    # newline in StdOut.
    rows = (
        "9300|9300|sluid-9300|COMPLETED|2026-05-01|2026-05-02|node001||60|cpu=8|/o|/e|alice||train\n"
        f"{later_job_name_lines}\n"
        "9301|9301|sluid-9301|COMPLETED|2026-05-01|2026-05-02|node001||60|cpu=8|/o\nut|/e|alice||eval\n"
    )
    _mock_sacct(mocker, rows)
    adapter = SlurmExecutionContextAdapter()

    with captured_logs("WARNING") as logged:
        contexts = adapter.discover_by_ids(["9300", "9301"])

    assert [(c["job_id"], c["std_out"], c["name"]) for c in contexts] == [
        ("9300", "/o", "train"),
        ("9301", "/o\nut", "eval"),
    ]
    assert adapter.discovery_incomplete is True
    assert logged == [warning]


@pytest.mark.parametrize(
    ("lines_before", "incomplete", "warnings"),
    [
        pytest.param("\n \t\r\n", False, [], id="blank-lines-before-the-first-row"),
        pytest.param(
            f"9401{'|' * 9}\n\n \n",
            True,
            ["sacct: skipped 1 row(s) that could not be read: 1 with fewer than 15 fields\n"],
            id="blank-lines-after-a-row-of-10-fields",
        ),
    ],
)
def test_a_blank_line_that_joins_no_row_is_skipped(mocker, captured_logs, lines_before, incomplete, warnings):
    # The blank lines are skipped. No line is added to a row of 10 fields, so only that row cannot be read.
    _mock_sacct(
        mocker,
        lines_before + "9400|9400|sluid-9400|COMPLETED|2026-05-01|2026-05-02|node001||60|cpu=8|/o|/e|alice||train\n",
    )
    adapter = SlurmExecutionContextAdapter()

    with captured_logs("WARNING") as logged:
        contexts = adapter.discover_by_ids(["9400"])

    assert [(c["job_id"], c["name"]) for c in contexts] == [("9400", "train")]
    assert adapter.discovery_incomplete is incomplete
    assert logged == warnings


def test_slurm_pre_2511_row_is_skipped(mocker):
    # SLURM 25.11+ is required; rows without SLUID are skipped with a warning
    # rather than fabricating an `id` from job_id.
    row = (
        "9100|9100||COMPLETED|2026-05-01T15:00:00|2026-05-01T15:30:00|node[001,003,005]||60|cpu=8|/o|/e|alice||train\n"
    )
    _mock_sacct(mocker, row)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["9100"])
    assert contexts == []


def test_sluid_present(mocker):
    _mock_sacct(mocker, FIXTURE.read_text())
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["1001"])
    assert contexts[0]["id"] == "sluid-aaaa-1001"
    assert contexts[0]["id"] == contexts[0]["sluid"]


def test_nodelist_expansion_range():
    assert _expand_nodelist("node[001-003]") == ["node001", "node002", "node003"]


def test_nodelist_expansion_csv():
    assert _expand_nodelist("node[001,003,005]") == ["node001", "node003", "node005"]


def test_nodelist_expansion_mixed_groups():
    assert _expand_nodelist("node[001-002],other[5-6]") == ["node001", "node002", "other5", "other6"]


def test_nodelist_expansion_bare():
    assert _expand_nodelist("node005") == ["node005"]


def test_nodelist_expansion_empty():
    assert _expand_nodelist("") == []
    assert _expand_nodelist("None assigned") == []


def test_nodelist_expansion_combined_range_and_csv():
    assert _expand_nodelist("node[001-002,005]") == ["node001", "node002", "node005"]


def test_discover_by_ids_passes_jobs_arg(mocker):
    run_mock = _mock_sacct(mocker, "")
    SlurmExecutionContextAdapter().discover_by_ids(["1", "5"])
    cmd = run_mock.call_args.args[0]
    assert "--jobs=1,5" in cmd
    # --duplicates keeps requeue history; -X would silently collapse to the
    # latest attempt and is intentionally absent.
    assert "--duplicates" in cmd
    assert "-X" not in cmd
    assert "--parsable2" in cmd
    assert "--noheader" in cmd


def test_requeue_attempts_emit_separate_contexts(mocker):
    _mock_sacct(mocker, FIXTURE.read_text())
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["2001"])

    # Mock returns the whole fixture; restrict to the requeued parent_job_id.
    ctxs2001 = [c for c in contexts if c["parent_job_id"] == "2001"]
    heads = [c for c in ctxs2001 if "step_id" not in c]
    assert len(heads) == 2, "expected two head rows for requeued parent_job_id 2001"

    by_ord = {c["attempt_ordinal"]: c for c in heads}
    assert set(by_ord) == {0, 1}

    first = by_ord[0]
    assert first["sluid"] == "sluid-rq-2001a"
    assert first["state"] == "NODE_FAIL"
    assert first["failed_node"] == "node011"
    assert first["nodes"] == ["node010", "node011", "node012"]
    assert first["start_time"] == datetime(2026, 5, 2, 8, 0, 0).astimezone()

    second = by_ord[1]
    assert second["sluid"] == "sluid-rq-2001b"
    assert second["state"] == "TIMEOUT"
    assert "failed_node" not in second
    assert second["nodes"] == ["node020", "node021", "node022"]
    assert second["start_time"] == datetime(2026, 5, 2, 9, 35, 0).astimezone()


def test_batch_and_extern_rows_filtered_but_numeric_steps_kept(mocker):
    # `.batch` and `.extern` are Slurm-internal wrappers; only `.0`, `.1`, ...
    # rows survive as their own ExecutionContext.
    _mock_sacct(mocker, FIXTURE.read_text())
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["2001"])
    job_ids = [c["job_id"] for c in contexts]
    assert "2001.batch" not in job_ids
    assert "2001.extern" not in job_ids
    assert "2001.0" in job_ids
    assert "2001.1" in job_ids


def test_step_rows_carry_step_id_and_share_parent_attempt_ordinal(mocker):
    _mock_sacct(mocker, FIXTURE.read_text())
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["2001"])

    # 2001 attempt 1 (sluid-rq-2001a): head + .0
    a1 = [c for c in contexts if c.get("sluid") == "sluid-rq-2001a"]
    assert len(a1) == 2
    assert all(c["attempt_ordinal"] == 0 for c in a1)
    a1_head = next(c for c in a1 if "step_id" not in c)
    a1_step0 = next(c for c in a1 if c.get("step_id") == "0")
    # Step uses its own (start_time, end_time) from the .0 row.
    assert a1_step0["start_time"] == datetime(2026, 5, 2, 8, 0, 30).astimezone()
    assert a1_step0["job_id"] == "2001.0"
    assert a1_step0["parent_job_id"] == "2001"
    # `id` is SLUID-rooted but disambiguated by step suffix.
    assert a1_head["id"] == "sluid-rq-2001a"
    assert a1_step0["id"] == "sluid-rq-2001a.0"

    # 2001 attempt 2 (sluid-rq-2001b): head + .0 + .1
    a2 = [c for c in contexts if c.get("sluid") == "sluid-rq-2001b"]
    assert len(a2) == 3
    assert all(c["attempt_ordinal"] == 1 for c in a2)
    step_ids = sorted(c.get("step_id") for c in a2 if c.get("step_id"))
    assert step_ids == ["0", "1"]
    a2_step1 = next(c for c in a2 if c.get("step_id") == "1")
    # Step .1 starts much later than its head, exercising distinct windows.
    assert a2_step1["start_time"] == datetime(2026, 5, 2, 15, 0, 0).astimezone()
    assert a2_step1["id"] == "sluid-rq-2001b.1"


def test_discover_by_time_range_filters_by_nodelist(mocker):
    _mock_sacct(mocker, FIXTURE.read_text())
    start = datetime(2026, 5, 1, 0, 0, 0)
    end = datetime(2026, 5, 2, 0, 0, 0)
    contexts = SlurmExecutionContextAdapter().discover_by_time_range(start, end, nodelist=["node001"])

    job_ids = {c["job_id"] for c in contexts}
    assert job_ids == {"1002", "1003", "1004"}


def test_discover_by_time_range_passes_time_args(mocker):
    """sacct does NOT accept a timezone offset in --starttime/--endtime, so
    tz-aware inputs must be converted into the slurmctld's local TZ and
    serialized without the offset suffix. With `cluster_tz="UTC"` and a UTC
    input, the times pass through verbatim sans offset."""
    from datetime import timezone

    run_mock = _mock_sacct(mocker, "")
    start = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 5, 1, 13, 0, 0, tzinfo=timezone.utc)
    SlurmExecutionContextAdapter(cluster_tz="UTC").discover_by_time_range(start, end)
    cmd = run_mock.call_args.args[0]
    assert "--starttime=2026-05-01T12:00:00" in cmd
    assert "--endtime=2026-05-01T13:00:00" in cmd
    # sacct rejects offsets - make sure none leaked through.
    assert not any("+00:00" in arg or "+0000" in arg for arg in cmd)


def test_discover_by_time_range_converts_to_cluster_tz(mocker):
    """When cluster_tz differs from the input's tz, the formatted sacct time
    must be the local equivalent of the same absolute instant."""
    from datetime import timezone

    run_mock = _mock_sacct(mocker, "")
    # 12:00 UTC == 08:00 America/New_York during DST (EDT, UTC-4).
    start = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 5, 1, 13, 0, 0, tzinfo=timezone.utc)
    SlurmExecutionContextAdapter(cluster_tz="America/New_York").discover_by_time_range(start, end)
    cmd = run_mock.call_args.args[0]
    assert "--starttime=2026-05-01T08:00:00" in cmd
    assert "--endtime=2026-05-01T09:00:00" in cmd


@pytest.mark.parametrize("by_ids", [False, True], ids=["time-range", "job-ids"])
def test_a_failed_sacct_query_returns_no_contexts_marks_discovery_incomplete_and_logs_the_cause(
    mocker, by_ids, captured_logs
):
    from datetime import timezone

    err = subprocess.CalledProcessError(returncode=1, cmd=[], stderr=b"sacct: error: Problem talking to the database")
    mocker.patch("subprocess.run", side_effect=err)
    adapter = SlurmExecutionContextAdapter(cluster_tz="UTC")
    start = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 5, 1, 13, 0, 0, tzinfo=timezone.utc)

    with captured_logs("WARNING") as logged:
        if by_ids:
            contexts = adapter.discover_by_ids(["4242"])
        else:
            contexts = adapter.discover_by_time_range(start, end)

    assert contexts == []
    assert adapter.discovery_incomplete is True
    assert any("sacct exited 1: sacct: error: Problem talking to the database" in line for line in logged)


@pytest.mark.parametrize("call", ["time-range", "job-ids", "no-selector"])
def test_a_complete_slurm_discovery_clears_the_incomplete_flag(mocker, call):
    from datetime import timezone

    _mock_sacct(mocker, "")
    adapter = SlurmExecutionContextAdapter(cluster_tz="UTC")
    adapter.discovery_incomplete = True
    start = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 5, 1, 13, 0, 0, tzinfo=timezone.utc)

    if call == "time-range":
        adapter.discover_by_time_range(start, end)
    elif call == "job-ids":
        adapter.discover_by_ids(["4242"])
    else:
        adapter.discover()

    assert adapter.discovery_incomplete is False


def test_nodelist_expansion_fqdn_suffix():
    """FQDN nodelists like `node[001-004].mgmt.example.com` must preserve the
    suffix on every expanded node, not lose it to the bare-name branch."""
    expanded = _expand_nodelist("node[001-004].mgmt.example.com")
    assert expanded == [
        "node001.mgmt.example.com",
        "node002.mgmt.example.com",
        "node003.mgmt.example.com",
        "node004.mgmt.example.com",
    ]


def test_nodelist_expansion_mixed_width_range():
    """`[9-010]` zero-pads to the wider of the two endpoints."""
    expanded = _expand_nodelist("node[9-010]")
    assert expanded == [f"node{n:03d}" for n in range(9, 11)]


def test_cluster_tz_anchors_naive_sacct_timestamps(mocker):
    """cluster_tz attaches the configured tz to naive sacct datetimes before normalization."""
    from zoneinfo import ZoneInfo

    row = (
        "5001|5001|sluid-tz-5001|COMPLETED|2026-05-01T12:00:00|2026-05-01T13:00:00|"
        "node100||60|cpu=8|/o|/e|alice||train\n"
    )
    _mock_sacct(mocker, row)
    contexts = SlurmExecutionContextAdapter(cluster_tz="America/Los_Angeles").discover_by_ids(["5001"])
    assert len(contexts) == 1
    ctx = contexts[0]
    # The naive sacct timestamp "12:00:00" is now anchored to LA tz, NOT the
    # test host's tz. Verify by checking the tzinfo on the returned datetime.
    assert ctx["start_time"].tzinfo == ZoneInfo("America/Los_Angeles")
    assert ctx["start_time"].hour == 12  # not shifted by host-tz conversion
    assert ctx["timezone"] == "America/Los_Angeles"


def test_cluster_tz_invalid_zone_raises():
    """An unknown IANA name fails fast at construction, not at first discover_by_ids."""
    import pytest

    with pytest.raises(ValueError, match="unknown cluster_tz"):
        SlurmExecutionContextAdapter(cluster_tz="Not/A/Zone")


def test_jobname_with_embedded_pipe_preserved(mocker):
    """sacct --parsable2 does not escape | inside JobName; the connector must rejoin."""
    # 17 fields: JobName is "etl|stage1|finalize" (3 pieces) split into 3 columns.
    row = (
        "6001|6001|sluid-pn-6001|COMPLETED|2026-05-01T12:00:00|2026-05-01T13:00:00|"
        "node200||60|cpu=8|/o|/e|bob||etl|stage1|finalize\n"
    )
    _mock_sacct(mocker, row)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["6001"])
    assert len(contexts) == 1
    # JobName overflow must be reassembled, not truncated.
    assert contexts[0]["name"] == "etl|stage1|finalize"
    # And the parsed identity fields must be unaffected.
    assert contexts[0]["job_id"] == "6001"
    assert contexts[0]["user_name"] == "bob"


def test_cancelled_plus_state_normalized(mocker):
    """sacct's transient `+` suffix on a CANCELLED state must not split downstream verdicts."""
    row = (
        "7001|7001|sluid-cx-7001|CANCELLED+|2026-05-01T12:00:00|2026-05-01T13:00:00|"
        "node300||60|cpu=8|/o|/e|carol||short\n"
    )
    _mock_sacct(mocker, row)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["7001"])
    assert contexts[0]["state"] == "CANCELLED"


def test_cancelled_by_state_normalized(mocker):
    """`CANCELLED by 9001` should yield state=CANCELLED, cancelled_by=9001 (independent of the
    `+` suffix path) so we lock down both branches of _parse_state."""
    row = (
        "7002|7002|sluid-cby-7002|CANCELLED by 9001|2026-05-01T12:00:00|2026-05-01T13:00:00|"
        "node300||60|cpu=8|/o|/e|carol||short\n"
    )
    _mock_sacct(mocker, row)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["7002"])
    assert contexts[0]["state"] == "CANCELLED"
    assert contexts[0]["cancelled_by"] == "9001"


def test_cancelled_by_root_uid_resolves_to_root(mocker):
    """sacct reports `CANCELLED by 0` for an admin scancel; the refiner rules match "root"."""
    row = (
        "7003|7003|sluid-cby-7003|CANCELLED by 0|2026-05-01T12:00:00|2026-05-01T13:00:00|"
        "node300||60|cpu=8|/o|/e|carol||short\n"
    )
    _mock_sacct(mocker, row)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["7003"])
    assert contexts[0]["cancelled_by"] == "root"


def test_uid0_step_of_timed_out_attempt_resolves_to_timeout(mocker):
    """slurmctld cancels the steps of a job that hit its time limit as UID 0.

    The step must resolve to `Timeout`, the identity the timeout rules match, not
    `root`; a root verdict turns an ordinary time-limit kill into Fail User.
    """
    rows = (
        "7004|7004|sluid-cby-7004|TIMEOUT|2026-05-01T12:00:00|2026-05-01T13:00:00|"
        "node300||60|cpu=8|/o|/e|carol||short\n"
        "7004.batch|7004.batch|sluid-cby-7004|CANCELLED|2026-05-01T12:00:00|2026-05-01T13:00:00|"
        "node300||60|cpu=8|||carol||batch\n"
        "7004.0|7004.0|sluid-cby-7004|CANCELLED by 0|2026-05-01T12:00:05|2026-05-01T13:00:00|"
        "node300||60|cpu=8|||carol||step0\n"
    )
    _mock_sacct(mocker, rows)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["7004"])
    by_id = {c["job_id"]: c for c in contexts}
    assert by_id["7004"]["state"] == "TIMEOUT"
    assert "cancelled_by" not in by_id["7004"]
    assert by_id["7004.0"]["state"] == "TIMEOUT"
    assert by_id["7004.0"]["cancelled_by"] == "Timeout"


def test_uid0_step_of_cancelled_attempt_resolves_to_root(mocker):
    """An operator scancel cancels the head and its steps as UID 0; every row is root."""
    rows = (
        "7006|7006|sluid-cby-7006|CANCELLED by 0|2026-05-01T12:00:00|2026-05-01T12:10:00|"
        "node300||60|cpu=8|/o|/e|carol||short\n"
        "7006.0|7006.0|sluid-cby-7006|CANCELLED by 0|2026-05-01T12:00:05|2026-05-01T12:10:00|"
        "node300||60|cpu=8|||carol||step0\n"
    )
    _mock_sacct(mocker, rows)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["7006"])
    assert [c["cancelled_by"] for c in contexts] == ["root", "root"]


def test_timeout_of_one_requeue_attempt_does_not_leak_to_another(mocker):
    """TIMEOUT is per attempt (SLUID). A UID 0 step of a different attempt of the same jobid stays root."""
    rows = (
        "7007|7007|sluid-cby-7007a|CANCELLED by 0|2026-05-01T12:00:00|2026-05-01T12:10:00|"
        "node300||60|cpu=8|/o|/e|carol||short\n"
        "7007.0|7007.0|sluid-cby-7007a|CANCELLED by 0|2026-05-01T12:00:05|2026-05-01T12:10:00|"
        "node300||60|cpu=8|||carol||step0\n"
        "7007|7007|sluid-cby-7007b|TIMEOUT|2026-05-01T12:20:00|2026-05-01T13:20:00|"
        "node301||60|cpu=8|/o|/e|carol||short\n"
        "7007.0|7007.0|sluid-cby-7007b|CANCELLED by 0|2026-05-01T12:20:05|2026-05-01T13:20:00|"
        "node301||60|cpu=8|||carol||step0\n"
    )
    _mock_sacct(mocker, rows)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["7007"])
    steps = {c["sluid"]: c["cancelled_by"] for c in contexts if c.get("step_id") == "0"}
    assert steps == {"sluid-cby-7007a": "root", "sluid-cby-7007b": "Timeout"}


def test_uid0_step_cancelled_before_the_limit_of_a_timed_out_attempt_resolves_to_root(mocker):
    """An operator cancels one step, and the job runs on until it hits its time limit.

    The head ends TIMEOUT, but the step ended 50 minutes before the 60-minute limit,
    so slurmctld did not end it: the cancel was root's, not the limit's.
    """
    rows = (
        "7009|7009|sluid-cby-7009|TIMEOUT|2026-05-01T12:00:00|2026-05-01T13:00:00|"
        "node300||60|cpu=8|/o|/e|carol||short\n"
        "7009.0|7009.0|sluid-cby-7009|CANCELLED by 0|2026-05-01T12:00:05|2026-05-01T12:10:00|"
        "node300||60|cpu=8|||carol||step0\n"
        "7009.1|7009.1|sluid-cby-7009|CANCELLED by 0|2026-05-01T12:10:05|2026-05-01T13:00:00|"
        "node300||60|cpu=8|||carol||step1\n"
    )
    _mock_sacct(mocker, rows)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["7009"])
    by_id = {c["job_id"]: c for c in contexts}
    assert by_id["7009.0"]["cancelled_by"] == "root"
    assert by_id["7009.1"]["cancelled_by"] == "Timeout"


@pytest.mark.parametrize(
    ("step_end", "expected"),
    [
        ("2026-03-08T03:00:00", "root"),
        ("2026-03-08T03:30:00", "Timeout"),
    ],
    ids=["ended-before-elapsed-limit", "ran-to-elapsed-limit"],
)
def test_uid0_step_of_timed_out_attempt_across_a_dst_change_compares_elapsed_time(mocker, step_end, expected):
    """The limit is elapsed time, so a spring-forward change moves its local deadline an hour later.

    In New York the clock skips 02:00 to 03:00 on 2026-03-08. A job that starts at
    01:30 EST with a 60-minute limit times out at 03:30 EDT. A step that ended at
    03:00 EDT had run 30 minutes, so an operator cancelled it. Adding the limit to
    the local start time gives 02:30, which would wrongly make that step `Timeout`.
    """
    rows = (
        "7011|7011|sluid-cby-7011|TIMEOUT|2026-03-08T01:30:00|2026-03-08T03:30:00|"
        "node300||60|cpu=8|/o|/e|carol||short\n"
        f"7011.0|7011.0|sluid-cby-7011|CANCELLED by 0|2026-03-08T01:30:05|{step_end}|"
        "node300||60|cpu=8|||carol||step0\n"
    )
    _mock_sacct(mocker, rows)
    contexts = SlurmExecutionContextAdapter(cluster_tz="America/New_York").discover_by_ids(["7011"])
    by_id = {c["job_id"]: c for c in contexts}
    assert by_id["7011.0"]["cancelled_by"] == expected


@pytest.mark.parametrize(
    ("head_state", "head_cancelled_by"),
    [
        ("PREEMPTED", None),
        ("NODE_FAIL", None),
        ("CANCELLED by 4243", "4243"),
    ],
    ids=["preempted", "node-fail", "cancelled-by-user"],
)
def test_uid0_step_whose_head_was_not_cancelled_by_uid0_keeps_uid0(mocker, head_state, head_cancelled_by):
    """slurmctld also ends steps as UID 0 when it preempts a job or loses a node.

    Only a head that was itself cancelled by UID 0 shows that an operator ran
    `scancel`. Under any other non-TIMEOUT head the step keeps the raw UID 0, so
    a preemption, a node failure or a user's cancel is not reported as root.
    """
    rows = (
        f"7012|7012|sluid-cby-7012|{head_state}|2026-05-01T12:00:00|2026-05-01T12:10:00|"
        "node300||60|cpu=8|/o|/e|carol||short\n"
        "7012.0|7012.0|sluid-cby-7012|CANCELLED by 0|2026-05-01T12:00:05|2026-05-01T12:10:00|"
        "node300||60|cpu=8|||carol||step0\n"
    )
    _mock_sacct(mocker, rows)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["7012"])
    by_id = {c["job_id"]: c for c in contexts}
    assert by_id["7012"].get("cancelled_by") == head_cancelled_by
    assert by_id["7012.0"]["cancelled_by"] == "0"


def test_uid0_step_of_timed_out_attempt_without_a_limit_keeps_uid0(mocker):
    """Without the head's time limit there is no way to tell when the limit hit, so the raw UID 0 stays."""
    rows = (
        "7010|7010|sluid-cby-7010|TIMEOUT|2026-05-01T12:00:00|2026-05-01T13:00:00|"
        "node300|||cpu=8|/o|/e|carol||short\n"
        "7010.0|7010.0|sluid-cby-7010|CANCELLED by 0|2026-05-01T12:00:05|2026-05-01T13:00:00|"
        "node300|||cpu=8|||carol||step0\n"
    )
    _mock_sacct(mocker, rows)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["7010"])
    by_id = {c["job_id"]: c for c in contexts}
    assert "time_limit" not in by_id["7010"]
    assert by_id["7010.0"]["cancelled_by"] == "0"


def test_uid0_step_without_retained_head_keeps_uid0(mocker):
    """A head row with no Start or End is skipped, leaving its UID 0 step orphaned.

    Without the head there is no way to tell a time-limit kill from a scancel. The
    step keeps the raw UID 0 the connector sent before resolution existed, rather
    than a guessed `root` or `Timeout`, and the scheduler's value is not lost.
    """
    rows = (
        "7008|7008|sluid-cby-7008|TIMEOUT|Unknown|Unknown|"
        "node300||60|cpu=8|/o|/e|carol||short\n"
        "7008.0|7008.0|sluid-cby-7008|CANCELLED by 0|2026-05-01T12:00:05|2026-05-01T13:00:00|"
        "node300||60|cpu=8|||carol||step0\n"
    )
    _mock_sacct(mocker, rows)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["7008"])
    assert [c["job_id"] for c in contexts] == ["7008.0"]
    assert contexts[0]["state"] == "CANCELLED"
    assert contexts[0]["cancelled_by"] == "0"


def test_cancelled_by_nonzero_uid_resolves_to_username(mocker):
    """Resolve a nonzero UID through the account database."""
    mocker.patch("pwd.getpwuid", return_value=mocker.Mock(pw_name="alice"))
    row = _row("7005", "7005", "sluid-cby-7005", "CANCELLED by 4243", "12:00:00", "13:00:00")
    _mock_sacct(mocker, row)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["7005"])
    assert contexts[0]["cancelled_by"] == "alice"


def test_array_step_row_decomposes_array_id_and_attempt_index(mocker):
    """An array step row (`<array>_<task>.<step>`) must decompose array_id and attempt_index."""
    # Head row for the array task, then its numeric step.
    head = (
        "8000_5|8123|sluid-arr-8000-5|COMPLETED|2026-05-01T12:00:00|2026-05-01T12:30:00|"
        "node400||60|cpu=8|/o|/e|dora||train-array\n"
    )
    step = (
        "8000_5.0|8123|sluid-arr-8000-5|COMPLETED|2026-05-01T12:01:00|2026-05-01T12:29:00|"
        "node400||60|cpu=8|/o|/e|dora||train-array\n"
    )
    _mock_sacct(mocker, head + step)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["8000_5"])
    assert len(contexts) == 2
    step_ctx = next(c for c in contexts if c.get("step_id") == "0")
    # The bug being regressed: array decomposition used to fail on step rows
    # because _ARRAY_JOB_RE was matched against `job_id` (which has the `.0`
    # suffix), not `parent_job_id`. Now both head and step carry array_id /
    # attempt_index, so {std_out} templates with %A/%a render correctly on
    # array step rows.
    assert step_ctx["array_id"] == "8000"
    assert step_ctx["attempt_index"] == 5


def test_std_out_path_with_slurm_tokens_is_resolved_at_ctx_boundary(mocker):
    """The Slurm ECA pre-renders `%j`/`%x`/`${SLURM_*}` tokens in
    `StdOut`/`StdErr` BEFORE writing them to the cross-cutting
    ExecutionContext. Downstream consumers (local_file log connector) see
    fully-resolved filesystem paths and never need to parse Slurm-shaped
    token syntax. Verifies architectural rule 3: Slurm-specific parsing
    lives inside the Slurm connector, not in cross-cutting code."""
    # sacct row with StdOut/StdErr templates that carry Slurm tokens.
    # 15-field --parsable2 row: JobID|JobIDRaw|SLUID|State|Start|End|NodeList|
    # FailedNode|TimelimitRaw|AllocTRES|StdOut|StdErr|User|WorkDir|JobName
    row = (
        "9100|9100|sluid-9100|COMPLETED|2026-05-01T12:00:00|2026-05-01T12:30:00"
        "|node005||60|cpu=8,mem=32G|"
        "/path/to/logs/%u/%x/%j.out|/path/to/logs/${SLURM_JOB_NAME}/${SLURM_JOBID}.err|"
        "alice||train-mnist"
    )
    _mock_sacct(mocker, row)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["9100"])
    assert len(contexts) == 1
    ctx = contexts[0]
    # %j → JobIDRaw, %x → JobName, %u → User
    assert ctx["std_out"] == "/path/to/logs/alice/train-mnist/9100.out"
    # ${SLURM_JOB_NAME} → name, ${SLURM_JOBID} → JobIDRaw
    assert ctx["std_err"] == "/path/to/logs/train-mnist/9100.err"


def test_std_out_with_array_tokens_resolves_at_ctx_boundary(mocker):
    """Array-task tokens %A (array_id) and %a (attempt_index) also
    pre-resolve at the Slurm ECA boundary, using the decomposed
    `array_id`/`attempt_index` fields rather than the joined `1234_5`
    string."""
    row = (
        "8200_3|8201|sluid-8201|COMPLETED|2026-05-01T12:00:00|2026-05-01T12:30:00"
        "|node005||60|cpu=8|"
        "/path/to/logs/%A_%a.out|/path/to/logs/${SLURM_ARRAY_JOB_ID}_${SLURM_ARRAY_TASK_ID}.err|"
        "alice||x"
    )
    _mock_sacct(mocker, row)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["8200_3"])
    assert len(contexts) == 1
    ctx = contexts[0]
    assert ctx["array_id"] == "8200"
    assert ctx["attempt_index"] == 3
    assert ctx["std_out"] == "/path/to/logs/8200_3.out"
    assert ctx["std_err"] == "/path/to/logs/8200_3.err"


def _row(job_id, job_id_raw, sluid, state, start, end, std_out="", work_dir=""):
    return (
        f"{job_id}|{job_id_raw}|{sluid}|{state}|2026-05-01T{start}|2026-05-01T{end}|node001||60|cpu=8|"
        f"{std_out}||alice|{work_dir}|train\n"
    )


def test_relative_std_out_is_anchored_to_work_dir(mocker):
    _mock_sacct(mocker, _row("9500", "9500", "s-rel", "COMPLETED", "12:00:00", "13:00:00", "logs/%j.out", "/w/run"))
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["9500"])
    assert contexts[0]["std_out"] == "/w/run/logs/9500.out"


def test_step_log_tokens_drop_the_step_suffix(mocker):
    """%j and %A never carry a step's `.N` suffix; %A of a non-array job is its job id."""
    rows = _row("9600", "9600", "s-tok", "FAILED", "12:00:00", "13:00:00", "/l/%j-%A.out")
    rows += _row("9600.1", "9600.1", "s-tok", "FAILED", "12:30:00", "12:40:00", "/l/%j.step%A.out")
    _mock_sacct(mocker, rows)
    by_id = {c["id"]: c for c in SlurmExecutionContextAdapter().discover_by_ids(["9600"])}
    assert by_id["s-tok"]["std_out"] == "/l/9600-9600.out"
    assert by_id["s-tok.1"]["std_out"] == "/l/9600.step9600.out"


def test_cancelled_by_uid_resolves_to_username(mocker):
    """The attribution rules key root cancellations on the username `root`."""
    lookup = mocker.patch("pwd.getpwuid")
    _mock_sacct(mocker, _row("9400", "9400", "s-root", "CANCELLED by 0", "12:00:00", "13:00:00"))
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["9400"])
    assert contexts[0]["cancelled_by"] == "root"
    lookup.assert_not_called()


def test_cancelled_by_unknown_uid_stays_numeric(mocker):
    mocker.patch("pwd.getpwuid", side_effect=KeyError(4242))
    _mock_sacct(mocker, _row("9401", "9401", "s-uid", "CANCELLED by 4242", "12:00:00", "13:00:00"))
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["9401"])
    assert contexts[0]["cancelled_by"] == "4242"


def test_heterogeneous_step_components_stay_distinct(mocker):
    """Slurm renders component M of step N as `.N+M`; both components are attributed."""
    rows = _row("9300", "9300", "s-het", "FAILED", "12:00:00", "13:00:00")
    rows += _row("9300.0+0", "9300.0+0", "s-het", "FAILED", "12:00:10", "13:00:00")
    rows += _row("9300.0+1", "9300.0+1", "s-het", "COMPLETED", "12:00:10", "13:00:00")
    _mock_sacct(mocker, rows)
    contexts = SlurmExecutionContextAdapter().discover_by_ids(["9300"])
    assert sorted(c["id"] for c in contexts) == ["s-het", "s-het.0+0", "s-het.0+1"]


def test_steps_inherit_head_log_paths(mocker):
    """A step without its own StdOut reads the job's log; a step with one keeps it."""
    rows = _row("9610", "9610", "s-inh", "FAILED", "12:00:00", "13:00:00", "/l/%j.out")
    rows += _row("9610.0", "9610.0", "s-inh", "FAILED", "12:00:10", "12:59:00")
    rows += _row("9610.1", "9610.1", "s-inh", "FAILED", "12:30:00", "12:40:00", "/l/%j.step.out")
    _mock_sacct(mocker, rows)
    by_id = {c["id"]: c for c in SlurmExecutionContextAdapter().discover_by_ids(["9610"])}
    assert by_id["s-inh.0"]["std_out"] == "/l/9610.out"
    assert by_id["s-inh.1"]["std_out"] == "/l/9610.step.out"


def test_step_gets_head_allocation_as_job_window(mocker):
    rows = _row("9620", "9620", "s-win", "TIMEOUT", "12:00:00", "13:00:00")
    rows += _row("9620.0", "9620.0", "s-win", "FAILED", "12:00:10", "12:59:00")
    _mock_sacct(mocker, rows)
    by_id = {c["id"]: c for c in SlurmExecutionContextAdapter().discover_by_ids(["9620"])}
    head, step = by_id["s-win"], by_id["s-win.0"]
    assert step["job_start_time"] == head["start_time"]
    assert step["job_end_time"] == head["end_time"]
    assert step["start_time"] != head["start_time"]
    assert "job_start_time" not in head


def test_requeued_head_marks_bare_cancelled_step_requeued(mocker):
    rows = _row("9700", "9700", "s-rq", "REQUEUED", "12:00:00", "13:00:00")
    rows += _row("9700.0", "9700.0", "s-rq", "CANCELLED", "12:00:10", "13:00:00")
    rows += _row("9700.1", "9700.1", "s-rq", "CANCELLED by 4243", "12:00:10", "13:00:00")
    mocker.patch("pwd.getpwuid", side_effect=KeyError(4243))
    _mock_sacct(mocker, rows)
    by_id = {c["id"]: c for c in SlurmExecutionContextAdapter().discover_by_ids(["9700"])}
    assert by_id["s-rq.0"]["state"] == "REQUEUED"
    # An explicit canceller is not scheduler teardown.
    assert by_id["s-rq.1"]["state"] == "CANCELLED"


def test_timeout_head_marks_its_only_step_timeout(mocker):
    rows = _row("9800", "9800", "s-to", "TIMEOUT", "12:00:00", "13:00:00")
    rows += _row("9800.0", "9800.0", "s-to", "CANCELLED", "12:00:10", "13:00:00")
    _mock_sacct(mocker, rows)
    by_id = {c["id"]: c for c in SlurmExecutionContextAdapter().discover_by_ids(["9800"])}
    assert by_id["s-to.0"]["state"] == "TIMEOUT"
    # With several steps the timeout cannot be pinned on one; the fixture's
    # TIMEOUT attempt has two COMPLETED steps that stay COMPLETED.
    _mock_sacct(mocker, FIXTURE.read_text())
    steps = [c for c in SlurmExecutionContextAdapter().discover_by_ids(["2001"]) if c["sluid"] == "sluid-rq-2001b"]
    assert {c["state"] for c in steps if "step_id" in c} == {"COMPLETED"}


def test_timeout_head_leaves_several_failed_steps_alone(mocker):
    rows = _row("9810", "9810", "s-to2", "TIMEOUT", "12:00:00", "13:00:00")
    rows += _row("9810.0", "9810.0", "s-to2", "FAILED", "12:00:10", "12:30:00")
    rows += _row("9810.1", "9810.1", "s-to2", "CANCELLED", "12:30:10", "13:00:00")
    _mock_sacct(mocker, rows)
    steps = [c for c in SlurmExecutionContextAdapter().discover_by_ids(["9810"]) if "step_id" in c]
    assert sorted(c["state"] for c in steps) == ["CANCELLED", "FAILED"]
