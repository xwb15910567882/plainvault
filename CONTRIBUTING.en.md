# Feedback and contributions

You do not have to write code to help improve PlainVault. A small problem you actually encountered, or a sentence that confused you, is useful feedback.

[English quick start](docs/quickstart.en.md) · [English overview](README.en.md) · [中文反馈与参与](CONTRIBUTING.md)

## Share your experience

Start with the public fictional example in the quick start. You do not need to import your own chats, profile, or work documents.

If Issues is available on the GitHub project page, select New issue and choose the [trial feedback template (English / Chinese)](.github/ISSUE_TEMPLATE/trial-feedback.md) or the [bug or contribution template (English / Chinese)](.github/ISSUE_TEMPLATE/bug-or-contribution.md). You can fill in the issue in English. The following short prompts are enough; use whichever fit your experience.

**For a trial or usability suggestion**

- What were you trying to do?
- Which step was clear, confusing or unsuccessful?
- What one change would help? (Optional)

**For a bug or a specific improvement**

- What problem would you like to solve?
- How can someone reproduce it with fictional or bundled example data? (Skip this for a general suggestion.)
- What did you expect, and what actually happened?
- Which PlainVault version and operating system are you using? If relevant, include the Python or Node version and a short, redacted error code. It is fine to say “not sure.”

You do not need to attach files or screenshots. Feedback may help determine future work, but it does not guarantee acceptance, a fix, or a response within a set time.

## Protect your privacy before posting

**Public GitHub issues, comments and contributions are not a private inbox.** Do not post real chat transcripts, personal profiles, private vaults, work files, databases, raw logs, account identifiers, contact details, credentials, configuration files, real absolute paths, usernames, device identifiers, or screenshots containing such information.

Use the repository's fictional examples, or create the smallest fictional example that illustrates the problem. A relative repository path, a few reproducible steps, and a redacted error code are usually enough.

If you suspect a privacy leak, unauthorized access, or a security vulnerability, stop the affected operation. Do not publicly disclose real data, credentials, or exploit details that could be misused. Describe the affected version and broad impact without sensitive information, and wait until an appropriate secure communication method can be confirmed.

## Contribute documentation or code

- PlainVault welcomes clearer explanations, accessibility improvements, translations, fictional examples and targeted tests. For a substantial feature, privacy-boundary change or backwards-incompatible change, first explain the problem and trade-offs so the approach can be discussed.
- Work in an independent branch or copy; keep each pull request focused. Explain what changed, why, how you verified it, and what you could not verify.
- Submit only material that you have the right to contribute and agree to distribute under this project's [MIT license](LICENSE). Check the source, permissions and licensing conditions of any third-party material. Never commit private configuration, client histories, or real user data.
- Keep the project's intended boundaries: local-first use, limited access, explicit user approval, preservation of originals and separate candidate exports. Do not weaken those boundaries just to make a test pass.

The English guide is a new entry point, not a promise that all software, examples and the desktop interface have been translated. Feedback about unfamiliar Chinese labels and confusing translations is particularly helpful.

## Test a change

Ordinary trial participants do not need to run tests. Tool contributors can use **Python 3.12+** from a complete, disposable copy of the package containing only fictional data:

~~~sh
python -B -m ops lint --root vault --gate
python -B -m ops check-skills --root .
python -B -X utf8 -m unittest discover -s ops/tests -v
~~~

For relevant features, follow the test instructions in the [offline organizer guide](closeout/README.md), [desktop extension guide](extras/desktop-closeout.md), [version management guide](g1/README.md), or [offline handoff tool guide](offline/README.md) (currently in Chinese).

On Windows, the disposable package and working directories must be outside real knowledge bases, sync roots and client directories, and must not sit beneath path segments such as `AppData` or `LocalAppData`. The default system temporary directory may be in AppData; use an explicitly selected separate test location instead. Do not disable path protection to make tests pass. Tkinter, a trusted compatible Node executable, and a local model service are optional, feature-specific dependencies, not requirements for the basic Markdown experience.

Report the actual commands, test results, operating system and limitations. Passing fictional-data tests is not evidence that a real client's private history, another operating system, cross-device sync or independent recovery has been verified.
