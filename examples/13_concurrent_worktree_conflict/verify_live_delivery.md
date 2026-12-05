{{ rules }}

Use the two sorted arrays below as the complete file evidence. Set `passed` to true only if they have the same length and every entry matches at the same position. On failure, describe the specific missing, extra, or mismatched entry in `missing_items`. The Worktree is awaiting delivery, so Git status and commit history have no bearing on this comparison. Return the verdict as JSON using the required fields.

{{ previous.output.splitlines() | last | default("File evidence is unavailable. Report that the comparison cannot be made.") }}
