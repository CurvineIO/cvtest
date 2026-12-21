"""Deterministic launch waves for a plan.

The executor lands in M1; M0 only needs the order and the caps to be explicit,
so a dry run shows exactly what would start together. A wave is the largest
batch that fits both the plan's concurrency and each job's module cap.
"""


def waves(plan):
    jobs = plan["jobs"]
    order = {job["id"]: index for index, job in enumerate(jobs)}
    deps = {job["id"]: set(job.get("depends_on", [])) for job in jobs}
    module = {job["id"]: job.get("module") for job in jobs}
    limit = {job["id"]: job.get("max_parallel", 1) for job in jobs}
    kind = {job["id"]: job.get("kind") for job in jobs}
    concurrency = plan.get("concurrency", 1)

    remaining = [jid for jid in order]
    done = set()
    result = []
    while remaining:
        ready = [jid for jid in remaining if deps[jid] <= done]
        if not ready:
            raise ValueError("job dependencies contain a cycle")
        batch = []
        used = {}
        for job_id in ready:
            # Performance measurements and chaos injections must never share
            # hosts with another job, so each occupies a wave by itself.
            if kind[job_id] in ("perf", "chaos"):
                if batch:
                    continue
                batch.append(job_id)
                break
            key = module[job_id]
            if used.get(key, 0) >= limit[job_id]:
                continue
            batch.append(job_id)
            used[key] = used.get(key, 0) + 1
            if len(batch) >= concurrency:
                break
        if not batch:
            raise ValueError("no job fits the current caps")
        result.append(batch)
        for job_id in batch:
            remaining.remove(job_id)
            done.add(job_id)
    return result
