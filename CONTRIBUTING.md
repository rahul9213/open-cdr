# Contributing

Small, focused pull requests are welcome. For a new file type, open an issue
first so we can agree on the cleaning method.

Rules every change must keep:

- Never copy original bytes to the output.
- Parse untrusted files only in the worker, never on the host.
- Treat worker output as untrusted.
- Block the file on any error.

Add a test for each change, and run `pytest` both with and without
`CDR_TEST_SANDBOX=1`.

Never attach live malware to an issue or pull request. Report security problems
through the repository's **Security** tab, not in a public issue.
