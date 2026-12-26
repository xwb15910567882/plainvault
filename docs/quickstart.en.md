# Try PlainVault in 3–5 minutes: pick up where someone left off

[简体中文](quickstart.md) · [English overview](../README.en.md)

Imagine that you worked with one AI assistant yesterday. Today you have a new assistant and no previous chat history. Can you find the right version and the next action from ordinary files alone?

Try the fictional Neighborhood Open Day project included in the package. **No AI, Python, Obsidian, or personal information is needed.** Three to five minutes after extracting the package is a target, not a promise. The current source templates are mainly in Chinese; this guide gives the exact paths and translated prompts so you can follow them without knowing Chinese. Tools and templates are not yet fully localized.

## 1. Find the current status

Extract the package into a new, independent folder, away from any private vault. Open [CURRENT.md](../vault/projects/community/CURRENT.md) at `vault/projects/community/CURRENT.md` using any text editor. If links are not clickable, open the paths manually.

Find these labels in the source:

| Source label | English meaning |
|---|---|
| 现行依据 | Current authoritative version |
| 历史只读版本 | Historical version, read-only |
| 唯一下一步 | The one next action |

Which version is current? What is the next task? Do not change anything.

## 2. Compare the two dates

Open the [approved registration notice](../vault/projects/community/docs/registration-v0.2.md) and the [deadline-check draft](../vault/projects/community/drafts/deadline-check-draft.md). Their paths are under `vault/projects/community/docs/` and `vault/projects/community/drafts/` respectively.

- `报名截止` means registration deadline. The notice lists April 8, 2026 at 18:00.
- `物料统计` means supply count. The draft lists April 7, 2026 at 18:00.

How far apart are these dates? Does the draft alone justify changing the deadline? All dates and details are fictional.

## 3. Check the decision record

Open [DECISIONS.md](../vault/projects/community/DECISIONS.md). Look for D-001 and D-002. D-001 records approval of version v0.2; D-002 limits this task to checking and proposing revisions in the draft, leaving the approved document and pointer alone.

<details>
<summary>Check your answer</summary>

The current registration notice is **v0.2**. The supply count is **24 hours earlier** than the registration deadline. If that count date is correct, last-day registrations may be missed. Verify it before suggesting an adjustment. Keep the approved v0.2, historical v0.1 and current pointer unchanged. Any authorized suggestion belongs in the draft until the person responsible decides whether to approve a new version.

</details>

You just found a project state, the correct revision and the next decision without the old chat. These English descriptions are translations to help you read the original examples, not a second authoritative copy of their contents.

## Optional: try a new AI conversation

Only if the assistant can really access your **fictional example folder** and you explicitly authorize read access, paste this instruction:

> This is the fictional PlainVault example. Start at `vault/AGENTS.md` and follow the index to the community event registration project. Tell me which version is approved, how far apart the two dates are, and what should happen next. Give the file paths and evidence. Read only: do not change files. If you cannot access the local files, say so.

If an assistant cannot access local files, you can provide the minimum relevant, approved, redacted excerpts yourself, with their paths and revisions. It may discuss them, but must not claim it has opened or saved local files. Do not upload your whole private vault for this exercise.

## Keep exploring

Open the [English interactive walkthrough](demo.en.html) **locally in the extracted folder**. GitHub may show HTML source instead of rendering it. Read the [English project overview](../README.en.md) or the [contribution guide](../CONTRIBUTING.en.md). Optional tools have additional requirements; they are not needed for this first experiment.
