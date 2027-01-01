# PlainVault (本心库)

**Your knowledge and memory should not depend on one AI assistant, application, or device.**

You spend an afternoon working with an AI assistant, then start a new conversation and have to explain everything again. You revise a document several times and cannot tell which version you agreed to use. PlainVault gives you a place to keep the information that matters, in ordinary Markdown files you control.

It is a local-first knowledge system for personal preferences, project progress, decisions, and useful experience. You can read it with any text editor, use it with an assistant that has permission to read your files, or work with it without AI at all. No background memory service, vector database, plugin, or AI account is required for the basic experience.

[**Download v1.3.3**](https://github.com/xwb15910567882/plainvault/archive/refs/tags/v1.3.3.zip) · [**Try the English quick start**](docs/quickstart.en.md) · [Watch the walkthrough (English narration, English & Chinese captions)](https://github.com/xwb15910567882/plainvault/releases/download/v1.3.2/PlainVault-demo-bilingual.mp4) · [Feedback and contributions](CONTRIBUTING.en.md) · [中文介绍](README.md) · [MIT license](LICENSE)

> **Release note:** v1.3.3 improves long-text search previews, guidance in the two built-in skills, and project handoffs. Existing knowledge bases do not need to be reinitialized or migrated, and there are no new dependencies. The v1.3.2 bilingual guides and walkthrough remain available.
>
> **Language note:** the bundled examples, rule files, some exact section names, and the optional desktop interface are currently in Chinese. The English guides explain the first experience; they do not constitute a fully localized product. English-speaking users' experience still needs independent feedback.

## Try it in a few minutes

For a visual introduction, open [the English interactive demo](docs/demo.en.html) locally after extraction. GitHub may display HTML source rather than the rendered page. The demo uses fictional data and makes no AI calls.

Unzip the example package to a new, separate directory. Open the [English quick start](docs/quickstart.en.md) and work with the fictional community event project. You do not need Python, Obsidian, or an AI assistant. Allow about 3–5 minutes after extraction; it is a suggested starting point, not a time guarantee.

Your task is to answer three questions from the files: which registration notice is in force, whether two dates conflict, and what should happen next.

1. Open the [current project status](vault/projects/community/CURRENT.md).
2. Follow its links to the [approved registration notice](vault/projects/community/docs/registration-v0.2.md) and [working draft](vault/projects/community/drafts/deadline-check-draft.md).
3. Check the [decision record](vault/projects/community/DECISIONS.md) before suggesting a change.

All dates, people and work in this example are fictional. Nothing needs to be uploaded or modified.

<details>
<summary>Check the answer</summary>

Version v0.2 is approved. Registration closes at 6 p.m. on April 8, 2026; the draft mentions a materials count at 6 p.m. on April 7. The count is 24 hours earlier. If that date is accurate, the last day's registrations could be missed. Confirm the date first and place any proposed revision in the working draft after approval. Do not change the approved document, historical version or current pointer.

</details>

## What PlainVault helps you do

| Everyday problem | How PlainVault helps |
|---|---|
| A new AI conversation has no idea where you left off. | Keep a project's current state, approved decisions and next step in one place. A new assistant can use the same files when it has actual reading permission and your authorization. |
| Your long-term preferences are mixed with one-off requests. | Keep confirmed preferences in a [personal profile](vault/personal/USER.md) and read only the relevant section when needed. |
| Useful information is buried in chat history. | Use the optional offline organizer on a chat export you explicitly select. Review each original statement and its source yourself; the tool exports approved candidates separately, not directly into your profile. |
| Old versions are mixed up with current work. | Separate approved documents from drafts, retain the decision and source, and keep historical originals until a specific, authorized archive action is justified. |
| You are changing devices or worried about data loss. | Keep one authoritative copy and check the files actually received or recovered. External synchronization and independent backups remain separate responsibilities. |

A small project may fit on one page. A more complex project uses a project overview, one current status file and a decision record. The [knowledge base index](vault/AI-INDEX.md) points to the right place; there is no need to search the entire library on every request.

The longer-term goal is a personal knowledge system you can take with you, not a new service that ties you to one vendor. Optional tools help locate relevant sections, organize incoming material, check versions, and nominate older records for review before archival. Read-only checks can be scheduled by the owner; independent backups and verified recovery are separate from synchronization. Routine maintenance should become less demanding over time, while important changes remain under your control. See the [design vision (Chinese)](docs/vision.md) and [maintenance and scheduling notes (Chinese)](docs/sync-and-schedule.md).

## Use it with an assistant, if you want to

Only give an assistant access to the directory and material needed for the current task. For this example, a new conversation could start with:

> This is a fictional PlainVault example. You may read only the example directory I have explicitly selected. Start with vault/AGENTS.md, follow the index to the community event project, and tell me which version is approved, the difference between the two dates, and what still needs checking. Cite the relative file locations you actually read. Do not modify files or claim access you do not have.

If the assistant cannot read local files, share only the small, redacted excerpts you have personally approved and label their source and version. A manually provided excerpt is not proof that an assistant accessed the original file.

The same principle applies to personal preferences: the [example profile](vault/personal/USER.md) is fictional. Long-term information should be confirmed by its owner. A request for a different answer style today need not change that profile.

## Optional tools

The following commands use Python 3.12 or later and the standard library. Run them from the original package root, using the fictional example first.

~~~sh
python -B -X utf8 -m ops lint --root vault --gate
python -B -X utf8 -m ops check-skills --root .
~~~

For literal search inside one active registered project, `ops search` centers long-line snippets on the matched terms within a bounded window (favoring the first query term if matches span too far). The top-level flag `snippet_truncated` is `true` if at least one returned snippet was shortened. It does not identify individual hits. Check `coverage_complete` separately to see whether the scan covered the entire requested scope. See the Chinese [workflow guide](docs/workflow.md) for the four-layer skill check and [handoff guide](docs/handoff.md) for low-noise continuation notes.

The personal-profile reader can return the declared section names, then one exact approved section. The Chinese section heading in the second command must match the bundled template; it is not an English command alias.

~~~sh
python -B -X utf8 -m ops read-user --root vault
python -B -X utf8 -m ops read-user --root vault --section "工作语言与输出偏好"
~~~

These commands parse the profile locally and return only the allowed map or requested section. This is not file-level encryption or automatic sensitivity classification. Do not put material in a file that the local process must not touch.

For your own separate starter, use an existing empty directory outside the tool package. The default layout remains compatible with earlier releases; the V2 layout is optional.

~~~sh
python -B -m ops init --target "<existing-empty-directory>" --layout v2
~~~

Keep the original downloaded tool package: initialization creates the data templates and skills, not another copy of the tools and full manuals. Run subsequent tool commands from the original package root, pointing to your own vault explicitly.

### Organize a fictional chat export

The [offline closeout guide (Chinese)](docs/demo-closeout.md) uses a bundled fictional statement to demonstrate selecting, reviewing and exporting a candidate. It does not require an AI model or access to real client logs. An approved candidate is still a proposed addition; a write to the actual personal profile requires separate authorization and verification.

The [optional Windows desktop guide (Chinese)](extras/desktop-closeout.md) describes selecting known-format Codex, Antigravity and DSH session logs. It needs Python with Tkinter. Compressed DSH logs additionally require a compatible, explicitly selected and trusted local Node executable. Discovery lists bounded file metadata; confirmed preview, screening or source rechecks read the selected bounded log into local memory. Incremental bookmarks limit the messages processed and saved, not which bytes of that file the process reads.

The default workflow is offline. An optional local-model connection needs a separately approved service; a loopback address alone does not prove that the service retains data privately or never forwards requests. If in doubt, use offline screening.

## Privacy, ownership and limits

- Keep sensitive personal or project information out of examples and public material. Local access and sending data to a model or service are separate permissions. Credentials such as passwords, API keys and tokens do not belong in the knowledge base, logs or model input.
- The tools do not automatically scan private conversations in the background, write a personal profile, publish files, delete historical material, or install synchronization and backup services.
- Keep originals and approved decisions. Do not treat a green check, an AI response or a candidate export as approval to make changes.
- Synchronization can propagate mistakes and deletions. Maintain an independent backup and test recovery into a separate location before relying on it.

**What has been tested:** v1.3.1 passed 313 automated tests in isolated fictional-data environments on Windows, including optional desktop workflows exercised by automated test actions. This does not establish compatibility with every client, real personal history, other operating systems, real local model services, cross-device synchronization, independent-media recovery or day-to-day use by actual people. Those need their own verification. The English trial guide is new and has not yet been validated by English-speaking users.

## Help improve PlainVault

You do not need to write code. If you try the fictional example, telling us where you got stuck or what was unclear is useful. Start with the [English feedback and contribution guide](CONTRIBUTING.en.md). Please use fictional examples rather than posting private material.

More detailed manuals are available in Chinese in the [main README](README.md), with links to the workflow, privacy, handoff, version management and recovery documentation.

**v1.3.2 onboarding checks:** the bilingual entry points, fictional handoff/profile/closeout walkthroughs and feedback templates were checked. The video uses actual browser operations and replays genuine command output from fictional data; it is not a recording of real AI clients. No core program or template was changed. Real-world English-speaking users are still needed to validate the first-run experience.

[MIT license](LICENSE) · Copyright (c) 2026 Xwb
