# 4. Fix a Project's Persona at Creation

Date: 2026-12-16

## Status

Accepted.

## Context

A project has one persona. The persona gives the system prompt, the tools, the skills and the `MCP` servers for each turn in the project.

Lessons belong to a persona. Thea stores them in `~/.thea/lessons/<persona-id>.md` and loads them into each turn.

The Project Context dialog let the user change the persona of a project at any time. After a change, one project had chats that the old persona answered and chats that the new persona answers. The ratings in the project taught two sets of lessons. The project instructions were written for the old persona.

## Decision

The user chooses the persona of a project when the user creates the project. It never changes after that.

- The `update_project` command takes a name and instructions. It has no persona argument.
- The Project Context dialog shows the persona as read-only text.
- Existing projects keep the persona that they have now. There is no migration.

To use a different persona on the same folder, the user creates a new project.

## Consequences

- Each project has one set of lessons and one prompt for its full life.
- Users can no longer change the persona of a project. This is a change in behaviour.
- Two projects can point to the same folder with different personas. They have separate chats.
