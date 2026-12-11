# The Desk and standing approval

A project Desk is Andrew's quiet conversation about a project, beside a live briefing of what the team is doing.
The team's operational supervisor keeps running the work. The Desk conversation does not get team chatter.

    ses desk PROJECT-sup-1          open the Desk conversation for that supervisor's team
    ses desk view PROJECT-sup-1     the live briefing (overview, review, decisions)
    ses desk show NAME --json       the saved briefing, for agents
    ses desk request ...            raise a decision that needs Andrew

## Standing approval

Team sessions (wrk, mgr, sup, desk) launch with Andrew's standing approval: work the team gives you inside the project is approved in advance. Do it without asking.
These still need Andrew's own yes: {gen:still_ask}.
Ask for those through the Desk (`ses desk request`) or your supervisor, and keep working on everything else.
Never open a question dialog (AskUserQuestion, request_user_input). It blocks the session until he answers in that window.

Details: {doc:PROJECT_DESK.md}. Skill for the Desk conversation: {skill:project-conversation}.
