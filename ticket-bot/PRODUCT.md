# ShowTimes console product context

<!-- impeccable:product-schema 1 -->

This record applies only to `showtimes_bot`, not the other cinema applications in this repository.

## Platform

web

## Users

The owner uses a Windows desktop to operate time-sensitive ShowTimes special-event ticket attempts, including several independent browser jobs.

## Product Purpose

Configure an exact showtime and seat strategy, start or stop takeover, and inspect progress without confusing independent jobs.

## Operating Context

Flask/Jinja console on loopback port 5050. Each job has its own Chrome debug port, form settings, timing settings and logs. A mock-only preview on 5051 must not connect to ticketing or Discord.

## Capabilities and Constraints

Four seat modes and existing retry timings remain unchanged. Preserve job-scoped storage, API payloads and Discord configuration privacy. Stop at confirmOrder, with order submission and payment left to the user. UI changes must not interrupt active jobs.

## Confirmed Current Request

Redesign for higher information density and fast operation. Provide two switchable layouts: focused operation of the current job, and simultaneous status/log monitoring of multiple jobs. The user emphasized a real interface redesign rather than merely adding a mode toggle.

## Product Principles

- Keep the target job and its current state unambiguous.
- Keep high-frequency controls within the first desktop viewport.
- View switching never starts, stops or changes ticket attempts.
- Show uncertainty when status retrieval fails; stale information is not a stopped job.
