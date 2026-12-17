"""Read conversation metadata without activating a chat; never persist tickets."""
from __future__ import annotations

from typing import Any

from .im_protocol import first, parse_fields


# Only inspect the already exact-matched search item. Do not call its actions.
SEARCH_CONVERSATION_METADATA = """(node, target) => {
  let f=node[Object.keys(node).find(k=>k.startsWith('__reactFiber$'))];
  const seen=new WeakSet(), uids=new Set(), ids=new Set();
  let budget=1000;
  function walk(o,depth) {
    if(!o||typeof o!=='object'||depth>5||--budget<0||seen.has(o))return;
    seen.add(o);
    const ds=Object.getOwnPropertyDescriptors(o);
    const get=k=>ds[k]&&'value' in ds[k]?ds[k].value:undefined;
    const uid=get('uid')||get('user_id');
    const name=get('remark_name')||get('nickname')||get('name');
    if(uid&&name===target)uids.add(String(uid));
    const id=get('id')||get('conversationId')||get('conversation_id');
    if(typeof id==='string'&&id.includes(':'))ids.add(id);
    for(const [k,d] of Object.entries(ds)){
      if(!('value' in d)||/^(children|return|stateNode|_owner|context|ctx|parent)$/.test(k))continue;
      if(d.value&&typeof d.value==='object')walk(d.value,depth+1);
    }
  }
  for(let i=0;f&&i<8;i++,f=f.return){
    const p=f.memoizedProps, c=p?.item?.conversation;
    if(c){
      const id=typeof c==='string'?c:(c.id||c.conversationId||c.conversation_id);
      if(typeof id==='string')ids.add(id);
    }
    walk(p,0);
  }
  return {uids:[...uids],ids:[...ids]};
}"""


def parse_conversation(blob: bytes) -> dict[str, Any]:
    data = parse_fields(blob)
    participants = {
        str(uid) for _, item in parse_fields(first(data, 6, b"")).get(1, [])
        if (uid := first(parse_fields(item), 1))
    }
    setting = parse_fields(first(data, 51, b""))
    return {
        "id": first(data, 1, b"").decode("utf-8"),
        "shortId": first(data, 2),
        "type": first(data, 3),
        "ticket": first(data, 4, b"").decode("utf-8"),
        "inboxType": first(data, 9, 0),
        "participants": participants,
        "read_state": tuple(first(setting, n, 0) for n in (5, 14, 16)),
        "read_fields": tuple(n for n in (5, 14, 16) if n in setting),
        "unread_count": max(0, first(data, 10, 0) - first(setting, 16, 0)),
    }


def select_conversation(
    profile: dict[str, Any], conversations: dict[str, dict[str, Any]], own_uid: str,
) -> dict[str, Any]:
    ids = set(profile["ids"]) & conversations.keys()
    if len(ids) != 1:
        raise ValueError("Search did not resolve one known conversation")
    selected = conversations[next(iter(ids))]
    participants = selected["participants"]
    if (selected["type"] != 1 or len(participants) != 2 or own_uid not in participants
            or not selected["id"] or not selected["shortId"]):
        raise ValueError("Single-chat identity could not be verified")
    uids = set(profile["uids"])
    if uids and uids != participants - {own_uid}:
        raise ValueError("Search user does not match the conversation participant")
    return selected