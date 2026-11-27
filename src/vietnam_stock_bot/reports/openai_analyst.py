"""Opt-in, budgeted Responses API client with grounded structured output."""

import hashlib
import http.client
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from decimal import Decimal, InvalidOperation

from ..history import MARKET_TZ
from ..settings import PROJECT_ROOT

HOST = "api.openai.com"
MODEL = "OPENAI_MODEL"
TABLE = """CREATE TABLE IF NOT EXISTS ai_calls(
    id INTEGER PRIMARY KEY, day TEXT NOT NULL, cache_key TEXT NOT NULL,
    reserved INTEGER NOT NULL, usage TEXT, result TEXT
) STRICT"""
SECTIONS = ("summary","technical","valuation","financial","news","context","positive","negative","risks",
            "watch","bull","neutral","bear")


def schema(ids):
    row = {"type":"object","additionalProperties":False,"required":["evidence","stance"],
           "properties":{"evidence":{"type":"array","items":{"type":"string","enum":ids}},
                         "stance":{"type":"string","enum":["observe","positive","negative","uncertain"]}}}
    return {"type":"object","additionalProperties":False,"required":list(SECTIONS),
            "properties":dict.fromkeys(SECTIONS,row)}


def config():
    values = {key: os.environ.get(key,"") for key in (
        "AI_ENABLED","AI_PROVIDER",MODEL,"AI_WEB_SEARCH_ENABLED","AI_MAX_DETAILED_STOCKS",
        "AI_DAILY_BUDGET_USD","AI_REQUEST_RESERVE_USD","AI_WEB_SEARCH_RESERVE_USD",
        "AI_MONTHLY_BUDGET_USD","AI_MAX_OUTPUT_TOKENS","AI_TIMEOUT_SECONDS",
    )}
    return values


def status(path):
    values=config()
    usage=[]
    monthly=[]
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            day=datetime.now(MARKET_TZ).date().isoformat()
            usage=db.execute("SELECT reserved,usage FROM ai_calls WHERE day=?",(day,)).fetchall()
            monthly=db.execute("SELECT reserved,usage FROM ai_calls WHERE day LIKE ?",(day[:7]+"-%",)).fetchall()
    return {"enabled":values["AI_ENABLED"]=="true","model":values[MODEL] or None,
            "web_search":values["AI_WEB_SEARCH_ENABLED"]=="true","attempts_today":len(usage),
            "reserved_usd":str(Decimal(sum(row[0] for row in usage))/10**6),
            "reserved_month_usd":str(Decimal(sum(row[0] for row in monthly))/10**6),
            "tokens_month":sum(json.loads(row[1]).get("total_tokens",0) for row in monthly if row[1]),
            "max_output_tokens":values["AI_MAX_OUTPUT_TOKENS"] or "512",
            "timeout_seconds":values["AI_TIMEOUT_SECONDS"] or "18",
            "daily_budget_usd":values["AI_DAILY_BUDGET_USD"] or None,
            "monthly_budget_usd":values["AI_MONTHLY_BUDGET_USD"] or None,
            "cache":"same_request_and_vietnam_day",
            "tokens_today":sum(json.loads(row[1]).get("total_tokens",0) for row in usage if row[1])}


def _micros(raw):
    try:
        value=Decimal(raw)*10**6
        if not value.is_finite() or not 1<=value<=10**9 or value!=int(value):
            raise ValueError
        return int(value)
    except (InvalidOperation,ValueError):
        raise ValueError("AI_BUDGET_OR_RESERVE_INVALID") from None


def _post(body,key):
    connection=http.client.HTTPSConnection(HOST,timeout=_limits(config())[1])
    try:
        connection.request("POST","/v1/responses",body=body,
                           headers={"Authorization":"Bearer "+key,"Content-Type":"application/json"})
        response=connection.getresponse()
        if response.status!=200:
            return response.status,{},response.getheader("Retry-After")
        raw=response.read(1_000_001)
        if len(raw)>1_000_000:
            raise ValueError("AI_RESPONSE_TOO_LARGE")
        return response.status,json.loads(raw),None
    except (OSError,http.client.HTTPException):
        raise ValueError("AI_TRANSPORT_ERROR") from None
    finally:
        connection.close()


def _parse(response, valid_ids, search):
    if response.get("status")!="completed":
        raise ValueError("AI_INCOMPLETE")
    items=[part for item in response["output"] if item["type"]=="message"
           for part in item["content"] if part["type"]=="output_text"]
    if search:
        from urllib.parse import urlsplit
        urls={annotation["url"] for part in items for annotation in part.get("annotations",[])
              if annotation["type"]=="url_citation" and urlsplit(annotation["url"]).scheme=="https"
              and urlsplit(annotation["url"]).hostname and not urlsplit(annotation["url"]).username}
        return {"candidates":[{"url":url,"verification":"REVIEW_REQUIRED"} for url in sorted(urls)]}
    if len(items)!=1:
        raise ValueError("AI_OUTPUT_INVALID")
    return validate_selection(json.loads(items[0]["text"]), valid_ids)


def validate_selection(result, valid_ids):
    if not isinstance(result,dict) or set(result)!=set(SECTIONS):
        raise ValueError("AI_OUTPUT_INVALID")
    for row in result.values():
        if (not isinstance(row,dict) or set(row)!={"evidence","stance"}
                or row["stance"] not in ("observe","positive","negative","uncertain")
                or not isinstance(row["evidence"],list) or len(row["evidence"])>5
                or any(type(x) is not str or x not in valid_ids for x in row["evidence"])):
            raise ValueError("AI_OUTPUT_UNGROUNDED")
    return result


def _limits(values):
    tokens=int(values["AI_MAX_OUTPUT_TOKENS"] or 512)
    timeout=int(values["AI_TIMEOUT_SECONDS"] or 18)
    if not 128<=tokens<=4096 or not 2<=timeout<=60:
        raise ValueError("AI_LIMITS_INVALID")
    return tokens,timeout


def structured_body(model, facts, cap=512):
    safe=[{key:row[key] for key in ("id","symbol","code","value")} for row in facts]
    ids={row["id"] for row in safe}
    return json.dumps({
        "model":model,"store":False,"max_output_tokens":cap,
        "instructions":"Choose evidence IDs and tentative stance for each section. No new facts.",
        "input":json.dumps(safe),
        "text":{"format":{"type":"json_schema","name":"analyst","strict":True,"schema":schema(sorted(ids))}},
    }).encode()


def cached_selection(path, facts, now):
    values=config()
    if not facts or values["AI_ENABLED"]!="true" or not values[MODEL] or not path.exists():
        return None
    digest=hashlib.sha256(structured_body(values[MODEL],facts,_limits(values)[0])).hexdigest()
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        row=db.execute("SELECT result FROM ai_calls WHERE day=? AND cache_key=? AND result IS NOT NULL",
                       (now.astimezone(MARKET_TZ).date().isoformat(),digest)).fetchone()
    return json.loads(row[0]) if row else None


def public_numeric_facts(facts):
    if any(not isinstance(fact,dict) or fact.get("external_ai_allowed") is not True
           or fact.get("source")!="PUBLIC_APPROVED"
           for fact in facts):
        raise ValueError("AI_DATA_PERMISSION_BLOCKED")
    fields=("id","symbol","code","value")
    if any(not all(key in row for key in fields) for row in facts):
        raise ValueError("AI_EVIDENCE_NOT_NUMERIC")
    safe=[{key:row[key] for key in fields} for row in facts]
    if any(not re.fullmatch(r"F[0-9]{1,4}", str(row["id"]))
           or not re.fullmatch(r"[A-Z][A-Z0-9]{2}", str(row["symbol"]))
           or not re.fullmatch(r"[a-z][a-z0-9_]{0,49}", str(row["code"]))
           or not re.fullmatch(r"-?[0-9]{1,24}(?:\.[0-9]{1,12})?", str(row["value"])) for row in safe):
        raise ValueError("AI_EVIDENCE_NOT_NUMERIC")
    ids={row["id"] for row in safe}
    if len(ids)!=len(safe):
        raise ValueError("AI_DUPLICATE_EVIDENCE")
    return safe


def analyze(path, facts, *, approved=False, search_query=None, one_request=False):
    values=config()
    search=search_query is not None
    if not approved or values["AI_ENABLED"]!="true" or values["AI_PROVIDER"]!="openai" or not values[MODEL]:
        raise ValueError("AI_DISABLED_OR_NOT_APPROVED")
    if search and values["AI_WEB_SEARCH_ENABLED"]!="true":
        raise ValueError("AI_WEB_SEARCH_DISABLED")
    safe=public_numeric_facts(facts)
    if not search and not safe:
        raise ValueError("AI_NO_APPROVED_EVIDENCE")
    ids={row["id"] for row in safe}
    cap,_ = _limits(values)
    request={"model":values[MODEL],"store":False,"max_output_tokens":cap}
    if search:
        request.update(input=search_query, tools=[{"type":"web_search","search_context_size":"low"}],max_tool_calls=1)
        body=json.dumps(request).encode()
    else:
        body=structured_body(values[MODEL],facts,cap)
    if len(body)>16000:
        raise ValueError("AI_INPUT_TOO_LARGE")
    budget=_micros(values["AI_DAILY_BUDGET_USD"])
    monthly_budget=_micros(values["AI_MONTHLY_BUDGET_USD"])
    reserve=_micros(values["AI_WEB_SEARCH_RESERVE_USD"] if search else values["AI_REQUEST_RESERVE_USD"])
    digest=hashlib.sha256(body).hexdigest()
    path.parent.mkdir(parents=True,exist_ok=True)
    day=datetime.now(MARKET_TZ).date().isoformat()
    for attempt in range(1 if one_request else 2):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(TABLE)
            db.execute("BEGIN IMMEDIATE")
            cached=db.execute("SELECT result FROM ai_calls WHERE day=? AND cache_key=? AND result IS NOT NULL",
                              (day,digest)).fetchone()
            if cached and not one_request:
                return {"cached":True,"result":json.loads(cached[0])}
            if db.execute("SELECT coalesce(sum(reserved),0) FROM ai_calls WHERE day=?",(day,)).fetchone()[0]+reserve>budget:
                raise ValueError("AI_DAILY_BUDGET_EXCEEDED")
            if db.execute("SELECT coalesce(sum(reserved),0) FROM ai_calls WHERE day LIKE ?",
                          (day[:7]+"-%",)).fetchone()[0]+reserve>monthly_budget:
                raise ValueError("AI_MONTHLY_BUDGET_EXCEEDED")
            key=os.environ.get("OPENAI_API_KEY","")
            if not key:
                raise ValueError("OPENAI_API_KEY_MISSING")
            call_id=db.execute("INSERT INTO ai_calls(day,cache_key,reserved) VALUES(?,?,?)",(day,digest,reserve)).lastrowid
        code,response,delay=_post(body,key)
        if code==429 and not one_request and attempt==0 and isinstance(delay,str) and delay in {"1","2","3","4","5"}:
            time.sleep(int(delay))
            continue
        if code!=200:
            raise ValueError(f"AI_HTTP_{code}")
        usage={k:v for k,v in response.get("usage",{}).items()
               if k in {"input_tokens","output_tokens","total_tokens"} and type(v) is int and v>=0}
        with closing(sqlite3.connect(path)) as db,db:
            db.execute("UPDATE ai_calls SET usage=? WHERE id=?",(json.dumps(usage),call_id))
        try:
            result=_parse(response,ids,search)
        except (KeyError,TypeError,ValueError) as error:
            raise ValueError("AI_RESPONSE_INVALID_OR_UNGROUNDED") from None
        with closing(sqlite3.connect(path)) as db,db:
            db.execute("UPDATE ai_calls SET result=? WHERE id=?",(json.dumps(result),call_id))
        return {"cached":False,"result":result,"usage":usage}
