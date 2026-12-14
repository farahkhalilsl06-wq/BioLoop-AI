"""Third baseline: STATIC (fixed-rule) event automation, without an agent and without re-optimization.

Fixed policy (same events, data, goal, constraints and independent validation as the agentic workflow):
- vehicle_breakdown(v): drop v's trip; re-insert its requests (earliest window end first) into the other
  vehicles' existing trips by cheapest feasible insertion; requests that fit nowhere stay unserved.
- facility_capacity_drop(f, cap): while trips to f exceed the remaining capacity, remove the request with the
  latest window end (larger weight on ties) from them and try to re-insert it into trips to other compatible
  facilities; otherwise it stays unserved.
- vehicle_available(v): build one new trip for v from currently unserved eligible requests (earliest window end
  first, cheapest feasible insertion) to the compatible facility with most unserved weight.
- goal_change(target/mode): if more is needed, add unserved eligible requests by cheapest feasible insertion
  until the target is met; if mode=target and the plan exceeds the target, remove latest-window requests while
  the target stays met. Otherwise keep the plan.
Every accepted insertion keeps the whole plan valid (validation.validate_plan). Limitations: never re-orders
or re-assigns stops globally, never changes a trip's facility, never re-plans from scratch.
"""
import uuid

from bioloop.baselines import schedule_route
from bioloop.carbon_engine import Factors, TripInput, load_factors
from bioloop.data import Dataset, dataset_hash
from bioloop.models import Goal, Plan, VehicleStatus
from bioloop.optimizer import plan_metrics, plan_signature
from bioloop.osrm import Matrix
from bioloop.validation import to_min, validate_plan, validate_requests

POLICY_NAME = "static_fixed_rules_v1"


class _State:
    def __init__(self, plan: Plan, ds: Dataset, matrix: Matrix, booked: dict, allow_approximate: bool):
        self.ds, self.m, self.booked, self.approx = ds, matrix, booked, allow_approximate
        self.req = {r.id: r for r in ds.requests}
        self.veh = {v.id: v for v in ds.vehicles}
        self.fac = {f.id: f for f in ds.facilities}
        self.trips = {r.vehicle_id: (r.facility_id, [s.node for s in r.stops if s.kind == "pickup"])
                      for r in plan.routes}

    def plan(self, goal: Goal, factors: Factors) -> Plan:
        routes = tuple(schedule_route(self.veh[v], self.fac[f], [self.req[x] for x in ids], self.ds, self.m)
                       for v, (f, ids) in sorted(self.trips.items()) if ids)
        trips = [TripInput(self.veh[r.vehicle_id], r.distance_km, r.load_kg) for r in routes]
        h = dataset_hash(self.ds)
        return Plan(id=str(uuid.uuid4()), goal_id="static", version=1, alternative=POLICY_NAME, routes=routes,
                    metrics=plan_metrics(list(routes), trips, goal, factors, self.m, h), inputs_hash=h,
                    plan_hash=plan_signature(routes))

    def valid(self, goal: Goal, factors: Factors) -> bool:
        return validate_plan(self.plan(goal, factors), self.ds, self.m, booked_kg_by_facility=self.booked,
                             allow_approximate=self.approx).ok

    def served(self) -> set:
        return {x for _, ids in self.trips.values() for x in ids}

    def km(self, vid: str) -> float:
        f, ids = self.trips[vid]
        return schedule_route(self.veh[vid], self.fac[f], [self.req[x] for x in ids], self.ds, self.m).distance_km

    def insert(self, rid: str, vehicles: list[str], goal: Goal, factors: Factors) -> str | None:
        """Cheapest feasible insertion of one request into the given vehicles' trips."""
        best = None
        for vid in vehicles:
            f, ids = self.trips[vid]
            if self.veh[vid].status != VehicleStatus.available or self.req[rid].waste_type not in self.fac[f].accepted_types:
                continue
            base = self.km(vid) if ids else 0.0
            for pos in range(len(ids) + 1):
                self.trips[vid] = (f, ids[:pos] + [rid] + ids[pos:])
                if self.valid(goal, factors):
                    delta = self.km(vid) - base
                    if best is None or delta < best[0]:
                        best = (delta, vid, list(self.trips[vid][1]))
                self.trips[vid] = (f, ids)
        if best:
            self.trips[best[1]] = (self.trips[best[1]][0], best[2])
            return best[1]
        return None


def _edf(state: _State, ids) -> list[str]:
    return sorted(ids, key=lambda x: (to_min(state.req[x].window_end), x))


def static_response(event_type: str, payload: dict, old_plan: Plan, ds_after: Dataset, matrix: Matrix,
                    goal: Goal, booked_kg_by_facility: dict | None = None, factors: Factors | None = None,
                    allow_approximate: bool = False) -> dict:
    factors = factors or load_factors()
    booked = booked_kg_by_facility or {}
    st = _State(old_plan, ds_after, matrix, booked, allow_approximate)
    actions = []
    eligible = validate_requests(ds_after.requests, ds_after.facilities, ds_after.vehicles,
                                 service_date=goal.service_date).eligible

    if event_type == "vehicle_breakdown":
        v = payload["vehicle_id"]
        orphans = st.trips.pop(v, (None, []))[1]
        actions.append(f"removed trip of broken vehicle {v} ({len(orphans)} requests)")
        for rid in _edf(st, orphans):
            moved = st.insert(rid, list(st.trips), goal, factors)
            actions.append(f"{rid} -> {moved}" if moved else f"{rid} unserved (no feasible insertion)")
    elif event_type == "facility_capacity_drop":
        f, cap = payload["facility_id"], payload["new_capacity_kg"]
        removed = []
        def load():
            return sum(st.req[x].weight_kg for fac, ids in st.trips.values() if fac == f for x in ids)
        while load() > cap - booked.get(f, 0.0) + 1e-6:
            cands = [(to_min(st.req[x].window_end), st.req[x].weight_kg, v, x)
                     for v, (fac, ids) in st.trips.items() if fac == f for x in ids]
            _, _, v, x = max(cands)
            st.trips[v][1].remove(x)
            removed.append(x)
        actions.append(f"removed {removed} from trips to {f}")
        others = [v for v, (fac, _) in st.trips.items() if fac != f]
        for rid in _edf(st, removed):
            moved = st.insert(rid, others, goal, factors)
            actions.append(f"{rid} -> {moved}" if moved else f"{rid} unserved")
    elif event_type == "vehicle_available":
        v = payload["vehicle_id"]
        if v not in st.trips:
            unserved = [x for x in eligible if x not in st.served()]
            by_fac = {f.id: sum(st.req[x].weight_kg for x in unserved if st.req[x].waste_type in f.accepted_types)
                      for f in ds_after.facilities}
            st.trips[v] = (max(by_fac, key=by_fac.get), [])
            for rid in _edf(st, unserved):
                if st.insert(rid, [v], goal, factors):
                    actions.append(f"{rid} -> {v}")
            if not st.trips[v][1]:
                st.trips.pop(v)
                actions.append(f"no feasible request for {v}")
        else:
            actions.append(f"{v} already in the plan; kept")
    elif event_type == "goal_change":
        target = goal.target_kg
        collected = lambda: sum(st.req[x].weight_kg for x in st.served())   # noqa: E731
        if goal.mode == "max_recovery" or (target and collected() < target):
            for rid in _edf(st, [x for x in eligible if x not in st.served()]):
                if goal.mode == "target" and collected() >= target:
                    break
                if goal.max_kg and collected() + st.req[rid].weight_kg > goal.max_kg:
                    continue
                moved = st.insert(rid, list(st.trips), goal, factors)
                if moved:
                    actions.append(f"added {rid} -> {moved}")
        elif goal.mode == "target" and target:
            for rid in reversed(_edf(st, st.served())):
                if collected() - st.req[rid].weight_kg >= target:
                    for v, (fac, ids) in st.trips.items():
                        if rid in ids:
                            ids.remove(rid)
                            actions.append(f"trimmed {rid}")
        if not actions:
            actions.append("kept plan")

    plan = st.plan(goal, factors) if any(ids for _, ids in st.trips.values()) else None
    chk = validate_plan(plan, ds_after, matrix, booked_kg_by_facility=booked,
                        allow_approximate=allow_approximate) if plan else None
    return {"policy": POLICY_NAME, "plan": plan, "valid": bool(chk and chk.ok), "actions": actions,
            "violations": [v.code for v in chk.violations] if chk else [],
            "collected_kg": plan.metrics["collected_kg"] if plan else 0.0}
