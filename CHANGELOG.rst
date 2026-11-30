^^^^^^^^^^^^^^^^^^^^^^^^^^^
Changelog for package fairy
^^^^^^^^^^^^^^^^^^^^^^^^^^^

Unreleased
----------
* The README and the docs' home page list the ROSCon Italy talk
  (Bologna, 3 November 2026).
* ``mission_edit`` and ``mission_delete`` are now ``edit`` and ``delete``:
  the ``mission_`` prefix is kept for the mission in progress (start,
  record, status, close, abort), and the commands for saved missions have
  none, like ``list`` and ``export``. The old names still work until 1.0,
  with a note.
* Exported missions can go to cloud storage, through rclone (S3, Google
  Drive, OneDrive, Nextcloud, SFTP, ...; set up once with ``rclone
  config``, so fairy holds no credentials). ``export --upload`` copies each
  bundle and its ``.sha256`` as soon as it's written; ``upload`` copies
  bundles exported before (``upload --all``: those not uploaded yet).
  ``--delete-local`` deletes the local bundle once rclone has compared the
  copies. The destination is saved with ``setup --upload-to`` (new
  ``export.upload_to`` in ``robot_identity.yaml``) or given each time;
  in a terminal, ``setup --upload-to`` offers to install rclone and to run
  ``rclone config`` for a remote it doesn't know yet.
  The index records where each bundle went (DB version 6), ``prune``
  records it in the mission (``bags_pruned.uploaded_to``), and ``doctor``
  checks that rclone knows the remote. ``upload --mark-only`` records
  missions uploaded some other way (by hand), copying and checking
  nothing. ``list`` shows ✓↑ under Exp for uploaded missions and filters
  them (``--uploaded``, ``--not-uploaded``).
* ``export`` takes several missions at once (``export 3 2 1 -o
  /media/usb/``), in the order given; if one can't be found, nothing is
  exported.
* ``export --yesterday`` exports every mission recorded yesterday, like
  ``--today``.
* ``prune`` frees disk space: it deletes the recordings' data files of
  missions already exported, keeping everything else (each recording's
  ``metadata.yaml`` included). The bundle isn't looked for, since it's
  usually uploaded elsewhere and deleted: the export record is enough. The
  operator's name is always asked and recorded, with the export, in the
  new ``provenance.bags_pruned`` (record format 1.4); the files are
  deleted through ``sudo``. ``list`` marks pruned missions and filters
  them (``--pruned``, ``--not-pruned``); ``verify`` accepts them;
  ``export`` and ``repair`` refuse them.
* ``./update.sh`` updates a checkout and its install: a checkout on
  ``main`` moves to the newest release tag, one on another branch (e.g.
  ``devel``) to its newest commit. It shows what changes and asks, refuses
  uncommitted changes, reinstalls, restarts the watchdog and runs
  ``doctor``; while a recording is being captured, it waits.
* ``list --reverse`` shows the oldest missions instead of the latest, the
  oldest at the bottom, right above the prompt (with ``--all``, no
  scrolling up to find them).
* A batch ``export`` refuses an ``-o`` that names a bundle file
  (``-o all.zip``) instead of making a folder with that name.
* ``delete --yesterday`` deletes every mission recorded yesterday,
  like ``--today``, and ``delete`` takes several mission IDs; if
  one isn't found, nothing is deleted.
* ``delete``'s batch forms no longer ask a sudoer with a
  password-less rule for a password before deleting (``sudo true`` instead
  of ``sudo -v``, as ``prune`` does).

0.1.0 (2026-10-20)
------------------
First public release (0.1.0), for ROS 2 Jazzy on Ubuntu 24.04. It is
usable and field-tested on one robot, but nothing is stable yet: the
command line and the mission record format (schema 1.3) may still change
before 1.0.

* Missions: ``mission_start`` asks five plain-language questions (or takes
  them as options, for scripts and launch files); ``mission_record`` wraps
  ``ros2 bag record``, takes its options, and checks disk space, the
  briefing, the clock and any recording already running first; ``mission_close`` reviews the mission,
  grades its data quality, warns about duplicates, and saves or discards
  it; ``mission_status`` shows what is going on; ``mission_abort``,
  ``drop`` and ``adopt`` abandon a mission, take a recording out, or bring
  one in.
* A background watchdog service notices every recording, including plain
  ``ros2 bag record`` runs, the rosbag2 recorder node, and recorders inside
  Docker containers, and captures the context while it runs, retrying
  while ROS can't be reached. It follows the DDS settings the recording
  runs with (domain, RMW, discovery range), including those a container's
  start-up scripts export.
* Captured automatically: the robot and its owner, the ROS graph with
  every node's parameters, the URDF and ``/tf_static``, the sensors seen
  publishing, ROS and Python packages, Docker containers and their
  packages, hardware devices, USB power management and the udev rules that
  apply, system information, and the exact ROS F.A.I.R.y build that captured
  and saved each mission.
* Recording health: gaps, low data rates, clock jumps, cut-off recordings
  and declared sensors that never published, in plain language. Each
  mission is graded ok, degraded or poor, and ``list`` filters by grade.
* Archive: each mission is an RO-Crate folder with its recordings, a
  ``mission_record.json`` and a ``README.md``, checksummed file by file.
  Saving is crash-safe: an interrupted save is finished or rolled back,
  never left half-done.
* Afterwards: ``list`` (filters and word search), ``diff`` between two
  missions, ``verify`` of an archive or of an exported bundle without
  unpacking it, ``export`` to ``.zip``, ``.tar``, ``.tar.gz`` or
  ``.tar.zst``, ``mission_edit`` of the briefing (with ``--redact``),
  ``mission_delete``, ``repair`` of recordings made with a bad clock, and
  ``reindex``. Most verbs also print ``--json`` for scripts.
* Robot setup: ``setup`` writes the robot's identity, its sensors and
  recording defaults, and installs the watchdog service; its flags change
  one part later, and ``--refresh-env`` (or ``--from-container``) takes a
  changed ROS environment. ``doctor`` checks that the robot is ready and
  says how to fix what isn't. Operators record through the ``ros-fairy``
  group (``add_operator`` adds more accounts), and ``move_data`` moves the
  data to another disk.
* Installed with ``install.sh`` (pip, offering the optional tools the
  harvest uses) or in a colcon workspace; removed with ``uninstall.sh``,
  which keeps the saved missions. Documentation at
  https://mlisi1.github.io/ros_fairy/.

Known limits of this release:

* ROS 2 Jazzy only. Humble needs changes to ``install.sh`` and the
  recorder's keyboard controls.
* Meant for a robot's own computer: the watchdog follows every recording
  on the machine, so on a workstation it also follows unrelated ones.
* The robot's configuration is changed with ``setup``'s flags; there is no
  interactive editor yet.
