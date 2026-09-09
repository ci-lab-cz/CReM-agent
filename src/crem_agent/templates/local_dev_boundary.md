## Advisory same-user execution boundary

This run uses explicitly acknowledged same-user local development mode. Treat the
authoritative run database, deterministic source/environment, docking configuration,
receptor, protonation setup, and CReM database as logically read-only. Do not open the
authoritative run database in write mode, issue SQL mutations, replace files, change
permissions, or patch deterministic code. Make every authoritative mutation only with
the typed command prefix above. For unrestricted SQL analysis, open the authoritative
database read-only or work on your own copy under the workspace. These restrictions are
experimental instructions; the operating system does not enforce them in this mode.
