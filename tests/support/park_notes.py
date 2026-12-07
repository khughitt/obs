"""Park notes exactly as the tasks CLI wrote them in an isolated fixture store
(`tasks park` with the flags named in each comment; quiet/pin shapes from tasks-285422,
decision-only and dependency-wait shapes from tasks-251c13).
Strings are verbatim note texts; `parked (` is the only part the importer anchors on."""

QUIET_DEFAULT = "parked (waiting on user, quiet; idle, 30 min): next a"          # --reason quiet --minutes 30
QUIET_IDLE_TTY = "parked (waiting on user, quiet; idle, tty, 40 min): next b"     # --require idle --require tty --minutes 40
QUIET_RICH = ("parked (waiting on user, quiet; idle, user-present, sessions-exited=claude-code,codex, "
              "stop:dropbox, 50 min): next c")  # --require idle/user-present/sessions-exited=claude-code,codex/stop-service=dropbox
QUIET_RECORDS = "parked (waiting on user, quiet; records-exclusive, 10 min): next d"  # --require records-exclusive
QUIET_WAYLAND = "parked (waiting on user, quiet; wayland, 15 min): next e"        # --require wayland
QUIET_UNATTENDED = "parked (waiting on user, quiet; 20 min): next g"             # --require unattended
QUIET_TTY_PRESENT_ALL = "parked (waiting on user, quiet; tty, user-present, host:all, 25 min): next h"
QUIET_PINNED_PAREN = "parked (waiting on user, quiet; idle, 35 min; pin main@e5feb249[src/(b).rs,src/a.rs]): next f"
QUIET_IDLE_SESSIONS_PINNED = ("parked (waiting on user, quiet; idle, sessions-idle=all, 45 min; "
                              "pin main@e5feb249): next k")
REVIEW_PINNED_DECISION = ("parked (waiting on user, review; pin main@e5feb249, decision "
                          "85f5a1c0-655a-498f-9ec9-3d0af25d93df): next i")
DEPENDENCY_TWO_PINS = ("parked (waiting on agent, dependency; pin main@e5feb249[src/a.rs], "
                       "zz:dev@e5feb249[src/(b).rs]): next j")
REVIEW_DECISION_ONLY = ("parked (waiting on user, review, decision "
                        "0451668e-c216-4339-873e-703205d87453): next l")
DEPENDENCY_OPEN_DEPS = ("parked (waiting on agent, dependency; open deps: aa-faedb2, aa-c45471): next m")
DEPENDENCY_ON_DECISION = ("parked (waiting on agent, dependency; on decision "
                          "aa-faedb2:ea926ac3-2143-49fa-8766-332303564ef0): next n")
DEPENDENCY_OPEN_DEPS_AND_ON_DECISION = ("parked (waiting on agent, dependency; open deps: aa-faedb2; "
                                        "on decision aa-faedb2:ea926ac3-2143-49fa-8766-332303564ef0): next o")
DEPENDENCY_PIN_OPEN_DEPS_AND_ON_DECISION = ("parked (waiting on agent, dependency; pin main@78f53b1d[a.rs]; "
                                            "open deps: aa-faedb2; on decision "
                                            "aa-faedb2:ea926ac3-2143-49fa-8766-332303564ef0): next p")
