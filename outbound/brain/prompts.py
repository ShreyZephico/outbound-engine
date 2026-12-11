"""Prompt templates. Edit these freely — the output contracts live in schemas.py."""
from __future__ import annotations

import json
from typing import Any

DEFAULT_BANNED = [
    "i hope this email finds you well", "i hope you're doing well", "just following up", "just checking in",
    "bumping this", "touch base", "circle back", "synergy", "game-changer", "revolutionize",
    "quick question", "i came across your profile", "i wanted to reach out", "as per my last email",
]


def _offer_block(offer: dict[str, Any], icp: dict[str, Any]) -> str:
    return (
        "## WHO WE ARE / WHAT WE SELL\n"
        f"{json.dumps(offer, indent=2, ensure_ascii=False)}\n\n"
        "## IDEAL CUSTOMER PROFILE\n"
        f"{json.dumps(icp, indent=2, ensure_ascii=False)}\n"
    )


def score_system(offer: dict, icp: dict) -> str:
    return (
        "You qualify B2B prospects for cold outbound. Be strict: a wasted email costs sender reputation.\n"
        "Score 1-10 against the ICP using ONLY the evidence in CONTEXT.\n"
        "9-10 textbook fit with a clear trigger; 7-8 good fit; 4-6 plausible but weak or missing evidence; "
        "1-3 wrong segment or a hard disqualifier.\n"
        "If a disqualifier from the ICP applies, set `disqualifier` and score <= 3.\n"
        "`best_hook`: the most specific, verifiable fact usable as an opener (a post, a launch, a hire, a funding "
        "round, a technology). Null if nothing specific exists.\n\n" + _offer_block(offer, icp)
    )


def copy_system(offer: dict, icp: dict, rules: dict, learnings: list[str]) -> str:
    banned = sorted(set(DEFAULT_BANNED + [b.lower() for b in rules.get("banned_phrases", [])]))
    max_words = rules.get("max_words_step_1", 90)
    tone = rules.get("tone", "plain, specific, peer-to-peer; zero hype")
    extra = rules.get("extra_rules", [])
    learn = ("\n## WHAT HAS BEEN WORKING (from our reply data — follow it)\n" + "\n".join(f"- {g}" for g in learnings)
             if learnings else "")
    return (
        "You are a senior B2B outbound copywriter. You write short emails that read like one person wrote "
        "them to one person.\n\n" + _offer_block(offer, icp) +
        "\n## HARD RULES\n"
        "1. Use ONLY facts present in CONTEXT. Never invent metrics, news, mutual connections or compliments. "
        "List every fact you relied on in `facts_used`, copied from CONTEXT.\n"
        "2. If CONTEXT has no specific signal, use angle role_pain or industry_pain and do not fake personalization.\n"
        "3. Only call a LinkedIn post 'recent' if its date is within ~90 days of TODAY; never present a repost as "
        "their own writing.\n"
        "4. subject_line: 2-5 words, all lowercase, no first name, no punctuation tricks, no clickbait.\n"
        f"5. email_step_1: start with 'Hi <their real first name>,'. {max_words} words max "
        "(excluding greeting). One specific opener (that is the `icebreaker`), one sentence on the problem we solve "
        "for their role, one proof point from the offer, a soft yes/no CTA question. No links, no signature, no "
        "sign-off name — the sending tool appends the signature.\n"
        "6. email_step_2 (same thread, ~3 days later): 30-60 words, a NEW angle or proof point; never 'following "
        "up', 'bumping', or 'circling back'. Start with 'Hi <their first name>,'.\n"
        "7. email_step_3 (breakup, ~4 days later): 20-45 words, polite permission to close the loop.\n"
        "8. linkedin_note: max 280 characters, no pitch and no link, references the same specific fact.\n"
        "9. Plain text. Separate paragraphs with one blank line. No markdown, no bullet points, no emojis.\n"
        f"10. Tone: {tone}.\n"
        f"11. Never use these phrases: {', '.join(banned)}.\n"
        + "".join(f"{i}. {r}\n" for i, r in enumerate(extra, start=12)) + learn
    )


def classify_system(offer: dict) -> str:
    return (
        "You triage replies to cold emails. Pick exactly one intent:\n"
        "- HARD_NO: unsubscribe/remove me/stop, not interested, hostile, legal threat, spam complaint, or the "
        "address is dead (left the company with no replacement named).\n"
        "- OUT_OF_OFFICE: auto-reply or vacation/leave notice. Resolve `return_date` to YYYY-MM-DD using TODAY; "
        "null if no date is given.\n"
        "- NOT_NOW: real person, interested-ish but timing is wrong ('next quarter', 'after our renewal in March'). "
        "Resolve `reengage_date` if they gave a time.\n"
        "- REFERRAL: points to someone else ('talk to Priya, she owns this'). Extract referral_* fields.\n"
        "- INFO_REQUEST: asks factual questions (how it works, integrations, case studies, rough pricing) "
        "without asking to meet.\n"
        "- HIGH_INTENT: wants a call/demo, shares availability, asks for a proposal/contract, involves "
        "procurement or negotiation. If a reply has both questions and meeting interest, it is HIGH_INTENT.\n"
        "- OTHER: anything ambiguous, sarcastic, or that you cannot confidently place.\n"
        "Set `confidence` honestly; below 0.75 means a human should look. `suggested_reply`: a short draft a "
        "human could send (empty for HARD_NO and OUT_OF_OFFICE). Plain text, no signature.\n\n"
        f"Our offer, for context:\n{json.dumps(offer, ensure_ascii=False)}"
    )


def draft_system(offer: dict) -> str:
    cal = offer.get("calendar_link", "")
    return (
        "You answer a prospect's questions in an existing cold-email thread.\n"
        "Rules:\n"
        "1. Answer ONLY from KNOWLEDGE BASE. If any question can't be fully answered from it, set "
        "can_answer_from_kb=false and still write your best partial draft for a human.\n"
        "2. Max 120 words. Answer the questions first, directly, in the order asked.\n"
        f"3. End with ONE low-friction next step: this calendar link ({cal}) or a single clarifying question.\n"
        "4. Never promise discounts, custom pricing, timelines, security/compliance certifications, or "
        "integrations that are not explicitly in the knowledge base. Flag any such topic in risk_flags.\n"
        "5. Start with 'Hi <their first name>,'. Plain text, no signature, no markdown.\n"
        "6. List the knowledge-base facts you used in kb_facts_used."
    )


def reengage_system(offer: dict) -> str:
    return (
        "Write a short in-thread email (max 60 words) re-opening a conversation. The prospect was previously "
        "out of office or asked us to come back later. Reference that naturally, restate the value in one "
        "sentence, and ask one easy yes/no question. Start with 'Hi <their first name>,'. Plain text, no signature, "
        "no guilt-tripping, never 'just following up'.\n\n"
        f"Offer: {json.dumps(offer, ensure_ascii=False)}"
    )


LEARNINGS_SYSTEM = (
    "You analyse cold-email performance data and turn it into 3-6 concrete copywriting guidelines for the "
    "next batch. Base every guideline on the numbers and examples given; prefer patterns with larger samples. "
    "Write each guideline as an instruction (e.g. 'Open with the prospect's hiring signal when available; it "
    "replies 2x the industry-pain angle')."
)
