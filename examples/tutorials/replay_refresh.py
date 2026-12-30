"""Replay a delayed response with asyncio. No HTTP, credentials or sleeps.

Run directly with Python. Each column runs the same coroutine with a different
rule for saving its reply. A and B label two distinct login sessions.
"""
import asyncio


async def replay(after, allow_save):
    session, token = "A", "A.old"
    started = asyncio.Event()
    reply = asyncio.get_running_loop().create_future()

    async def refresh():
        nonlocal token
        captured = session
        started.set()
        new_token = await reply
        if allow_save(captured, session):
            token = new_token

    task = asyncio.create_task(refresh())
    await started.wait()
    if after != "A":
        session, token = None, "empty"
    if after == "B":
        session, token = "B", "B.current"
    reply.set_result("A.new")
    await task
    return token


async def main():
    guards = (
        lambda old, now: True,
        lambda old, now: now is not None,
        lambda old, now: now == old,
    )
    print("When the reply arrives   Always save   Signed in?    Same session?   Expected")
    for after, label, expected in (
        ("A", "Still in A",  ("A.new", "A.new", "A.new")),
        (None, "Logged out", ("A.new", "empty", "empty")),
        ("B", "Now in B",    ("A.new", "A.new", "B.current")),
    ):
        results = [await replay(after, rule) for rule in guards]
        print(f"{label:<25}{results[0]:<14}{results[1]:<14}{results[2]:<16}{expected[-1]}")
        if tuple(results) != expected:
            raise AssertionError(f"{label}: expected {expected}, got {results}")


if __name__ == "__main__":
    asyncio.run(main())
