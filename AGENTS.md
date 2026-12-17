# Star Cineplex Notifier - AI Agents Guide

## 0. Guidelines for AI Agents

### 0.1. Git & Version Control Protocol (CRITICAL RULES)

1. **NO Autonomous Commits — Explicit User Request Only**:
   - AI agents must **NEVER** create git commits on their own initiative.
   - Do NOT commit after making a change unless the user explicitly tells you to do so (e.g., *"commit your changes"*, *"use a commit for each logical change"*).
   - If unprompted, leave changes in the working tree or staged and report back to the user for review.
2. **Atomic Commits — One Commit per Logical Change**:
   - When the user instructs you to commit, strictly follow: **one commit for one logical change**.
   - Never combine unrelated features, bug fixes, or test additions into a single monolithic commit.
   - Keep commit messages short, concise, and structured with Conventional Commits syntax:
     - `feat: ...`
     - `fix: ...`
     - `test: ...`
     - `docs: ...`
3. **STRICT PROHIBITION: NEVER Push to Remote / Origin**:
   - Under **NO circumstances** should an AI agent ever execute `git push` or push commits/branches to GitHub or any remote repository.
   - Remote pushes, branch management, pull requests, and merges are strictly the user's prerogative.
