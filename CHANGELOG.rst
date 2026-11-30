^^^^^^^^^^^^^^^^^^^^^^^^^^^
Changelog for package fairy
^^^^^^^^^^^^^^^^^^^^^^^^^^^

0.2.0 (2026-11-30)
------------------
After the mission: free the robot's disk once missions are exported, send
them to cloud storage, and update an install in place. Still for ROS 2
Jazzy on Ubuntu 24.04; the command line and the record format may still
change before 1.0.

**New**

* ``prune`` frees disk space: it deletes the recordings' data files of
  missions already exported, keeping everything else (the record, README,
  RO-Crate and each recording's ``metadata.yaml`` and checksums). The
  export record is enough; the bundle isn't looked for, since it's usually
  uploaded elsewhere and deleted. The operator's name is asked and
  recorded in the mission with the export it relied on
  (``provenance.bags_pruned``); the files are deleted through ``sudo``.
  ``list`` marks pruned missions (``--pruned``, ``--not-pruned``),
  ``verify`` accepts them, ``export`` and ``repair`` refuse them.
* Uploads to cloud storage, through rclone (S3, Google Drive, OneDrive,
  Nextcloud, SFTP, ...; fairy holds no credentials):

  * ``ros2 fairy setup --upload-to REMOTE:folder`` saves the destination;
    in a terminal it offers to install rclone and to run ``rclone config``
    for a remote it doesn't know yet. ``doctor`` checks the remote.
  * ``export --upload`` (or ``--upload-to DEST``) copies each bundle and
    its ``.sha256`` as soon as it's written; ``upload`` sends bundles
    exported before (``--all``: those not uploaded yet).
  * ``--delete-local`` deletes the local bundle once rclone has compared
    the two copies.
  * ``upload --mark-only`` records missions uploaded some other way (by
    hand), copying and checking nothing.
  * ``list`` shows ✓↑ under Exp for uploaded missions and filters them
    (``--uploaded``, ``--not-uploaded``); ``prune`` records where the
    bundle went.

* ``./update.sh`` updates a checkout and its install: on ``main`` to the
  newest release, on another branch (e.g. ``devel``) to its newest commit.
  It shows what changes and asks, refuses uncommitted changes, reinstalls,
  restarts the watchdog and runs ``doctor``; while a recording is being
  captured, it waits.
* ``export`` takes several missions (``export 3 2 1 -o /media/usb/``), in
  the order given, and ``--yesterday`` like ``--today``.
* ``delete`` takes several mission IDs, and ``--yesterday`` like
  ``--today``. If one ID isn't found, nothing is deleted.
* ``list --reverse`` shows the oldest missions instead of the latest, the
  oldest last, right above the prompt.

**Changed**

* ``mission_edit`` and ``mission_delete`` are now ``edit`` and ``delete``.
  The ``mission_`` prefix is kept for the mission in progress (start,
  record, status, close, abort); commands on saved missions have none,
  like ``list`` and ``export``. The old names still work, with a note,
  until 1.0.

**Fixed**

* A batch ``export`` with an ``-o`` naming a bundle file (``-o all.zip``)
  made a folder with that name; it's now refused.
* ``delete``'s batch forms asked a sudoer with a password-less rule for a
  password anyway (``sudo -v``); they now use ``sudo true``, as ``prune``
  does.

**Documentation**

* The ``upload`` command, uploads in the operator guide and getting
  started, a troubleshooting section on exporting and uploading, and a new
  screenshot of an upload.
* The README and the docs' home page list the ROSCon Italy talk
  (Bologna, 3 November 2026).

**Upgrading**

* ``./update.sh`` from a checkout on ``main`` moves it to 0.2.0 (from
  0.1.0, which has no ``update.sh``: ``git pull`` and ``./install.sh``
  once).
* The mission index updates itself (database version 6) the first time
  a command uses it.
* Missions saved or pruned by 0.2.0 use record format 1.4, which only
  adds fields: 0.1.0 still reads them, setting the new ones aside.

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
