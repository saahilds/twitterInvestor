from __future__ import annotations

import re
from collections.abc import Iterable

from app.models.db_models import SignalAction
from app.models.schemas import TradeSignal
from app.parsing.buy_conviction import BuyConviction, infer_buy_conviction
from app.parsing.buy_intent import is_affirmative_buy_intent
from app.parsing.ml_action_classifier import ActionClassifier, ActionPrediction
from app.parsing.options_intent import is_options_contract_language
from app.parsing.portfolio_allocation import infer_portfolio_allocation_pct
from app.parsing.sell_fraction import (
    has_explicit_sell_sizing,
    has_portfolio_weight_reduction,
    infer_sell_fraction,
    infer_target_portfolio_pct,
)
from app.parsing.sell_intent import is_affirmative_sell_intent, is_past_sell_context_only
from app.parsing.short_intent import (
    extract_limit_price_for_ticker,
    is_levered_short_of_ticker,
    is_short_cover_for_ticker,
    is_short_open_for_ticker,
)
from app.parsing.signal_parser import RuleBasedSignalParser
from app.parsing.signal_segments import SignalSegment, bare_equity_tickers, segment_trade_units
from app.parsing.stop_loss_intent import (
    extract_stop_price,
    extract_stop_sell_fraction,
    is_stop_loss_setup,
    is_stop_move,
    is_stopped_out,
)
from app.parsing.text_normalize import extract_action_snippet
from app.parsing.trade_header import TradeHeaderKind, classify_trade_header, has_trade_header
from app.parsing.x_chrome import strip_embedded_quote, strip_x_page_chrome


def _buy_entry_price(text: str | None, ticker: str) -> float | None:
    """Stated fill for a buy: require ``$TICKER`` before ``at $X`` on that clause."""
    if not text or not ticker:
        return None
    tag = re.escape(ticker.upper())
    match = re.search(
        rf"\${tag}\b[\s\S]{{0,80}}?\bat\s*\$\s*(\d+(?:\.\d+)?)",
        text,
        re.IGNORECASE,
    )
    if match is None:
        return None
    price = float(match.group(1))
    return price if price > 0 else None


class HybridSignalParser:
    """Rules for ticker extraction; keywords + small ML model for buy/sell/ignore."""

    def __init__(
        self,
        known_tickers: Iterable[str],
        default_sell_fraction: float = 1.0,
        *,
        action_classifier: ActionClassifier | None = None,
        ml_min_confidence: float = 0.42,
        ml_min_margin: float = 0.08,
        keyword_clear_score: int = 3,
        trade_header_review_confidence: float = 0.5,
        non_header_min_confidence: float = 0.90,
    ) -> None:
        self._rules = RuleBasedSignalParser(
            known_tickers=known_tickers,
            default_sell_fraction=default_sell_fraction,
        )
        self._classifier = action_classifier or ActionClassifier.train()
        self._ml_min_confidence = ml_min_confidence
        self._ml_min_margin = ml_min_margin
        self._keyword_clear_score = keyword_clear_score
        self._trade_header_review_confidence = trade_header_review_confidence
        self._non_header_min_confidence = non_header_min_confidence

    def parse(
        self,
        text: str,
        source_tweet_id: str,
        *,
        extra_known_tickers: Iterable[str] | None = None,
    ) -> list[TradeSignal]:
        raw_text = strip_x_page_chrome(strip_embedded_quote(text.strip()))
        header_kind = classify_trade_header(raw_text)
        if header_kind == TradeHeaderKind.OPTIONS:
            return [
                self._rules._ignore_signal(raw_text, source_tweet_id, reason_score=0)
            ]
        force_trade = has_trade_header(raw_text)
        action_lead = extract_action_snippet(raw_text)
        segments = segment_trade_units(raw_text)
        if not segments:
            if force_trade:
                bare_segments = [
                    SignalSegment(ticker=ticker, local_text=action_lead, start=0, end=len(action_lead))
                    for ticker in bare_equity_tickers(action_lead)
                ]
                if bare_segments:
                    segments = bare_segments
            if not segments:
                # Fall back to rule parser (bare ticker / no cashtag cases).
                signals = self._rules.parse(
                    raw_text,
                    source_tweet_id,
                    extra_known_tickers=extra_known_tickers,
                )
                if force_trade:
                    return signals
                return [self._gate_non_header_trade(signal) for signal in signals]

        shared_action = self._infer_shared_tweet_action(raw_text, segments)
        # Trade-header multi-ticker: one governing verb/structure applies to all
        # cashtags when segments are not mixed (e.g. Cutting $A and $B).
        if force_trade and shared_action is None and len(segments) > 1:
            if not self._has_mixed_segment_keyword_actions(segments):
                shared_action = self._infer_structure_first_action(raw_text)

        if force_trade:
            already = {segment.ticker for segment in segments}
            for ticker in bare_equity_tickers(action_lead):
                if ticker in already:
                    continue
                segments.append(
                    SignalSegment(
                        ticker=ticker,
                        local_text=raw_text,
                        start=0,
                        end=len(raw_text),
                    )
                )
                already.add(ticker)

        signals = [
            self._classify_segment(
                segment,
                source_tweet_id,
                force_trade=force_trade,
                shared_action=shared_action,
                # Full tweet only when one action governs every ticker; mixed
                # Trade alerts (add + trim) keep per-segment local text.
                tweet_text=raw_text if shared_action is not None else None,
                full_tweet=raw_text,
            )
            for segment in segments
        ]
        parsed = RuleBasedSignalParser._dedupe_signals(signals)
        if force_trade:
            bare = set(bare_equity_tickers(action_lead))
            cashtags = {
                match.group(1).upper()
                for match in re.finditer(r"\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\b", raw_text)
            }
            for signal in parsed:
                if signal.ticker and signal.ticker.upper() in bare and signal.ticker.upper() not in cashtags:
                    signal.needs_review = True
                    signal.review_reason = "trade_header_bare_ticker"
                    signal.uncertain = True
                    signal.uncertain_reason = "trade_header_bare_ticker"
                    if signal.action not in {SignalAction.BUY, SignalAction.SELL}:
                        signal.action = (
                            SignalAction.SELL
                            if is_affirmative_sell_intent(raw_text)
                            and not is_affirmative_buy_intent(raw_text)
                            else SignalAction.BUY
                        )
        if header_kind in {TradeHeaderKind.EXIT, TradeHeaderKind.SWING_EXIT}:
            for signal in parsed:
                if not signal.ticker:
                    continue
                signal.action = SignalAction.SELL
                signal.swing_exit = header_kind == TradeHeaderKind.SWING_EXIT
                signal.needs_review = False
                signal.review_reason = None
                fraction = infer_sell_fraction(signal.raw_text or raw_text)
                signal.sell_fraction = fraction
                signal.sell_sizing_explicit = has_explicit_sell_sizing(signal.raw_text or raw_text)
        return parsed

    def _keyword_action(self, text: str) -> SignalAction | None:
        normalized = text.lower()
        buy_score = RuleBasedSignalParser._score(normalized, self._rules.buy_keywords)
        sell_score = RuleBasedSignalParser._score(normalized, self._rules.sell_keywords)
        if buy_score > sell_score and buy_score > 0:
            return SignalAction.BUY
        if sell_score > buy_score and sell_score > 0:
            return SignalAction.SELL
        return None

    def _has_mixed_segment_keyword_actions(self, segments: list[SignalSegment]) -> bool:
        actions = {
            action
            for segment in segments
            if (action := self._keyword_action(segment.local_text)) is not None
        }
        return len(actions) > 1

    def _infer_structure_first_action(self, text: str) -> SignalAction | None:
        """Deterministic Trade-alert action: structure → verb families → intent."""
        if is_stop_loss_setup(text) or is_options_contract_language(text):
            return None

        if has_portfolio_weight_reduction(text) or infer_target_portfolio_pct(text) is not None:
            return SignalAction.SELL

        keyword_action = self._keyword_action(text)
        buy_intent = is_affirmative_buy_intent(text)
        sell_intent = is_affirmative_sell_intent(text)
        if keyword_action is not None:
            # Past "added at $X" can look like a buy while the live move is a trim.
            # Do not let incidental sell tokens ("cash from the $X sell yesterday")
            # flip a clear upsize/add into a shared SELL.
            if keyword_action == SignalAction.BUY:
                if sell_intent and not buy_intent:
                    return SignalAction.SELL
                return SignalAction.BUY
            if keyword_action == SignalAction.SELL:
                if buy_intent and not sell_intent:
                    return SignalAction.BUY
                return SignalAction.SELL
            return keyword_action

        if sell_intent and not buy_intent:
            return SignalAction.SELL
        if buy_intent and not sell_intent:
            return SignalAction.BUY
        # Mixed buy+sell language (e.g. sold QCOM / opened GOOGL): do not
        # collapse to one shared action — classify per segment instead.
        if sell_intent and buy_intent:
            return None
        return None

    def _infer_shared_tweet_action(
        self,
        raw_text: str,
        segments: list[SignalSegment],
    ) -> SignalAction | None:
        """When one buy/sell phrase governs multiple tickers, reuse it for every segment."""
        if len(segments) <= 1:
            return None

        if self._has_mixed_segment_keyword_actions(segments):
            return None

        structure = self._infer_structure_first_action(raw_text)
        if structure is not None:
            return structure

        return None

    def _classify_segment(
        self,
        segment: SignalSegment,
        source_tweet_id: str,
        *,
        force_trade: bool = False,
        shared_action: SignalAction | None = None,
        tweet_text: str | None = None,
        full_tweet: str | None = None,
    ) -> TradeSignal:
        local = segment.local_text
        decision_text = tweet_text or local
        recap_context = full_tweet or decision_text
        stop_signal = self._maybe_stop_signal(
            segment,
            source_tweet_id,
            decision_text=decision_text,
            force_trade=force_trade,
        )
        if stop_signal is not None:
            return stop_signal
        short_signal = self._maybe_short_signal(
            segment,
            source_tweet_id,
            full_tweet=full_tweet,
            force_trade=force_trade,
        )
        if short_signal is not None:
            return short_signal
        if is_options_contract_language(local):
            return self._rules._ignore_signal(
                local,
                source_tweet_id,
                reason_score=0,
                ticker=segment.ticker,
            )
        # Cashtag only cited as prior-sale funding ("cash from the $NVDA sell").
        if segment.ticker and is_past_sell_context_only(segment.ticker, recap_context):
            return self._rules._ignore_signal(
                local,
                source_tweet_id,
                reason_score=0,
                ticker=segment.ticker,
            )

        if shared_action is not None:
            context = decision_text.lower()
            keywords = (
                self._rules.sell_keywords
                if shared_action == SignalAction.SELL
                else self._rules.buy_keywords
            )
            score = max(RuleBasedSignalParser._score(context, keywords), 3)
            signal = self._build_sized_signal(
                raw_text=tweet_text or segment.local_text,
                source_tweet_id=source_tweet_id,
                ticker=segment.ticker,
                action=shared_action,
                score=score,
                sizing_text=segment.local_text,
            )
            return signal if force_trade else self._gate_non_header_trade(signal)

        if force_trade:
            return self._force_trade_segment(
                segment,
                source_tweet_id,
                tweet_text=tweet_text,
                full_tweet=full_tweet,
            )

        rule_signal = self._rules._classify_segment(segment, source_tweet_id)

        if rule_signal.action == SignalAction.WATCH:
            return rule_signal

        keyword_action = (
            rule_signal.action
            if rule_signal.action != SignalAction.IGNORE
            and rule_signal.score >= self._keyword_clear_score
            else None
        )
        if keyword_action is not None:
            if keyword_action == SignalAction.SELL and not is_affirmative_sell_intent(local):
                return self._rules._ignore_signal(
                    local,
                    source_tweet_id,
                    reason_score=rule_signal.score,
                    ticker=rule_signal.ticker,
                )
            if keyword_action == SignalAction.BUY and not is_affirmative_buy_intent(local):
                return self._rules._ignore_signal(
                    local,
                    source_tweet_id,
                    reason_score=rule_signal.score,
                    ticker=rule_signal.ticker,
                )
            return self._gate_non_header_trade(rule_signal)

        ml_prediction = self._classifier.predict(local)
        if self._ml_usable(ml_prediction):
            if ml_prediction.action == SignalAction.SELL and not is_affirmative_sell_intent(local):
                return self._rules._ignore_signal(
                    local,
                    source_tweet_id,
                    reason_score=rule_signal.score,
                    ticker=rule_signal.ticker,
                )
            if ml_prediction.action == SignalAction.BUY and not is_affirmative_buy_intent(local):
                return self._rules._ignore_signal(
                    local,
                    source_tweet_id,
                    reason_score=rule_signal.score,
                    ticker=rule_signal.ticker,
                )
            return self._gate_non_header_trade(
                self._from_ml(
                    raw_text=local,
                    source_tweet_id=source_tweet_id,
                    ticker=segment.ticker,
                    prediction=ml_prediction,
                )
            )

        if rule_signal.action != SignalAction.IGNORE:
            if rule_signal.action == SignalAction.SELL and not is_affirmative_sell_intent(local):
                watch = self._rules._watch_signal(
                    local,
                    source_tweet_id,
                    segment.ticker,
                    rule_signal.score,
                )
                if watch is not None:
                    return watch
                return self._rules._ignore_signal(
                    local,
                    source_tweet_id,
                    reason_score=rule_signal.score,
                    ticker=segment.ticker,
                )
            if rule_signal.action == SignalAction.BUY and not is_affirmative_buy_intent(local):
                return self._rules._ignore_signal(
                    local,
                    source_tweet_id,
                    reason_score=rule_signal.score,
                    ticker=segment.ticker,
                )
            return self._gate_non_header_trade(rule_signal)

        watch = self._rules._watch_signal(
            local,
            source_tweet_id,
            segment.ticker,
            rule_signal.score,
        )
        if watch is not None:
            return watch

        return rule_signal

    def _gate_non_header_trade(self, signal: TradeSignal) -> TradeSignal:
        """Without a Trade header, only keep BUY/SELL above the confidence floor."""
        if signal.action not in {SignalAction.BUY, SignalAction.SELL}:
            return signal
        if signal.confidence >= self._non_header_min_confidence:
            return signal
        local = signal.raw_text
        ticker = signal.ticker or ""
        watch = self._rules._watch_signal(local, signal.source_tweet_id, ticker, signal.score)
        if watch is not None:
            return watch
        # Below the non-header confidence floor and not a watch: do not trade.
        # Keep the candidate so the supervisor can be asked about it.
        ignored = self._rules._ignore_signal(
            local,
            signal.source_tweet_id,
            reason_score=signal.score,
            ticker=signal.ticker,
        )
        ignored.uncertain = True
        ignored.uncertain_reason = "below_non_header_confidence"
        ignored.candidate_action = signal.action
        ignored.candidate_confidence = signal.confidence
        ignored.portfolio_allocation_pct = signal.portfolio_allocation_pct
        ignored.sell_fraction = signal.sell_fraction
        return ignored

    def _force_trade_segment(
        self,
        segment: SignalSegment,
        source_tweet_id: str,
        *,
        tweet_text: str | None = None,
        full_tweet: str | None = None,
    ) -> TradeSignal:
        """Under Trade header: structure → verbs → intent → ML; never IGNORE/WATCH.

        Exception: options contracts stay IGNORE (do not buy/sell the underlying).
        Stop setups become STOP_LOSS; stopped-out becomes STOPPED_OUT.
        Past-sale funding cashtags are also IGNORE.
        """
        local = segment.local_text
        # Prefer full-tweet context so multi-ticker tails inherit the governing verb.
        decision_text = tweet_text or local
        recap_context = full_tweet or decision_text
        stop_signal = self._maybe_stop_signal(
            segment,
            source_tweet_id,
            decision_text=decision_text,
            force_trade=True,
        )
        if stop_signal is not None:
            return stop_signal
        if is_options_contract_language(local):
            return self._rules._ignore_signal(
                local,
                source_tweet_id,
                reason_score=0,
                ticker=segment.ticker,
            )
        if segment.ticker and is_past_sell_context_only(segment.ticker, recap_context):
            return self._rules._ignore_signal(
                local,
                source_tweet_id,
                reason_score=0,
                ticker=segment.ticker,
            )
        action = self._infer_structure_first_action(decision_text)
        if action is not None:
            score = max(
                RuleBasedSignalParser._score(
                    decision_text.lower(),
                    self._rules.sell_keywords
                    if action == SignalAction.SELL
                    else self._rules.buy_keywords,
                ),
                3,
            )
            return self._build_sized_signal(
                raw_text=decision_text,
                source_tweet_id=source_tweet_id,
                ticker=segment.ticker,
                action=action,
                score=score,
                sizing_text=local,
            )

        prediction = self._classifier.predict_buy_sell(decision_text)
        needs_review = prediction.confidence < self._trade_header_review_confidence
        return self._from_ml(
            raw_text=decision_text,
            source_tweet_id=source_tweet_id,
            ticker=segment.ticker,
            prediction=prediction,
            needs_review=needs_review,
            review_reason="trade_header_low_conf" if needs_review else None,
            sizing_text=local,
        )

    def _short_context(self, segment: SignalSegment, full_tweet: str | None) -> str:
        """Local text plus a short lookbehind for a shared 'Shorted $A and $B'.

        The lookbehind stays near this cashtag. Price and intent still have to
        name this ticker; a prior short line alone is not enough.
        """
        local = segment.local_text
        if not full_tweet:
            return local
        start = max(0, segment.start - 80)
        window = full_tweet[start : segment.end]
        if local and local not in window:
            return f"{window}\n{local}"
        return window or local

    def _maybe_short_signal(
        self,
        segment: SignalSegment,
        source_tweet_id: str,
        *,
        full_tweet: str | None,
        force_trade: bool,
    ) -> TradeSignal | None:
        if not segment.ticker:
            return None
        local = segment.local_text
        context = self._short_context(segment, full_tweet)
        # Segment cuts often drop the leading "2x" from "(2x short $AMD)", so
        # check the full tweet before treating the underlying as a short sale.
        if full_tweet and is_levered_short_of_ticker(full_tweet, segment.ticker):
            return None
        if is_levered_short_of_ticker(context, segment.ticker) or is_levered_short_of_ticker(
            local, segment.ticker
        ):
            return None
        cover = is_short_cover_for_ticker(local, segment.ticker) or is_short_cover_for_ticker(
            context, segment.ticker
        )
        opening = is_short_open_for_ticker(local, segment.ticker) or is_short_open_for_ticker(
            context, segment.ticker
        )
        if not cover and not opening:
            return None
        # Same gate as stop-loss: only Trade-header posts auto-trade shorts.
        if not force_trade:
            return self._rules._ignore_signal(
                local,
                source_tweet_id,
                reason_score=0,
                ticker=segment.ticker,
            )
        # Price/size can sit just past a segment cut ("Shorted $PANW with 1%
        # port at $433.97" before the next cashtag). Prefer local, then a
        # short forward window from this cashtag in the full tweet.
        price = extract_limit_price_for_ticker(local, segment.ticker)
        if price is None:
            price = extract_limit_price_for_ticker(context, segment.ticker)
        if price is None and full_tweet:
            forward = full_tweet[segment.start : min(len(full_tweet), segment.end + 80)]
            price = extract_limit_price_for_ticker(forward, segment.ticker)
        allocation = infer_portfolio_allocation_pct(local)
        if allocation is None:
            allocation = infer_portfolio_allocation_pct(context, allow_from_to=False)
        if allocation is None and full_tweet:
            forward = full_tweet[segment.start : min(len(full_tweet), segment.end + 80)]
            allocation = infer_portfolio_allocation_pct(forward, allow_from_to=False)
        if cover:
            return TradeSignal(
                source_tweet_id=source_tweet_id,
                ticker=segment.ticker,
                action=SignalAction.BUY,
                confidence=0.95,
                strength="strong",
                score=8,
                raw_text=local or context,
                portfolio_allocation_pct=allocation,
                entry_price=price,
                cover_short=True,
            )
        return TradeSignal(
            source_tweet_id=source_tweet_id,
            ticker=segment.ticker,
            action=SignalAction.SELL,
            confidence=0.95,
            strength="strong",
            score=8,
            raw_text=local or context,
            portfolio_allocation_pct=allocation,
            entry_price=price,
            open_short=True,
        )

    def _maybe_stop_signal(
        self,
        segment: SignalSegment,
        source_tweet_id: str,
        *,
        decision_text: str,
        force_trade: bool,
    ) -> TradeSignal | None:
        # Prefer local segment text for price/fraction; fall back to decision text.
        local = segment.local_text
        context = local if (is_stop_loss_setup(local) or is_stopped_out(local)) else decision_text

        if is_stopped_out(context):
            if not force_trade:
                return self._rules._ignore_signal(
                    local,
                    source_tweet_id,
                    reason_score=0,
                    ticker=segment.ticker,
                )
            return TradeSignal(
                source_tweet_id=source_tweet_id,
                ticker=segment.ticker,
                action=SignalAction.STOPPED_OUT,
                confidence=0.9,
                strength="strong",
                score=8,
                raw_text=context,
                stop_price=extract_stop_price(context),
                sell_fraction=extract_stop_sell_fraction(context),
            )

        if not is_stop_loss_setup(context):
            return None

        if not force_trade:
            return self._rules._ignore_signal(
                local,
                source_tweet_id,
                reason_score=0,
                ticker=segment.ticker,
            )

        stop_price = extract_stop_price(context)
        return TradeSignal(
            source_tweet_id=source_tweet_id,
            ticker=segment.ticker,
            action=SignalAction.STOP_LOSS,
            confidence=0.92 if stop_price is not None else 0.7,
            strength="strong",
            score=9,
            raw_text=context,
            stop_price=stop_price,
            sell_fraction=extract_stop_sell_fraction(context),
            stop_replace=is_stop_move(context),
            needs_review=stop_price is None,
            review_reason="stop_missing_price" if stop_price is None else None,
        )

    def _build_sized_signal(
        self,
        *,
        raw_text: str,
        source_tweet_id: str,
        ticker: str,
        action: SignalAction,
        score: int,
        sizing_text: str | None = None,
    ) -> TradeSignal:
        confidence = min(0.99, 0.50 + (score * 0.08))
        strength = RuleBasedSignalParser._strength_from_score(score)
        sell_fraction = None
        target_portfolio_pct = None
        sell_sizing_explicit = False
        buy_conviction = None
        portfolio_allocation_pct = None
        # Prefer per-cashtag local text so shared-action multi-buys keep distinct %.
        size_from = sizing_text or raw_text
        if action == SignalAction.SELL:
            target_portfolio_pct = infer_target_portfolio_pct(size_from)
            if target_portfolio_pct is None and sizing_text:
                target_portfolio_pct = infer_target_portfolio_pct(raw_text)
            local_explicit = bool(sizing_text) and has_explicit_sell_sizing(sizing_text)
            tweet_explicit = has_explicit_sell_sizing(raw_text)
            sell_sizing_explicit = local_explicit or tweet_explicit
            if target_portfolio_pct is None:
                fraction_text = (
                    sizing_text
                    if local_explicit
                    else raw_text
                    if tweet_explicit
                    else size_from
                )
                sell_fraction = infer_sell_fraction(
                    fraction_text,
                    default_fraction=self._rules.default_sell_fraction,
                )
        elif action == SignalAction.BUY:
            buy_conviction = infer_buy_conviction(size_from)
            if sizing_text is not None and buy_conviction == BuyConviction.STANDARD:
                tweet_conviction = infer_buy_conviction(raw_text)
                if tweet_conviction != BuyConviction.STANDARD:
                    buy_conviction = tweet_conviction
            portfolio_allocation_pct = infer_portfolio_allocation_pct(size_from)
            if portfolio_allocation_pct is None and sizing_text:
                # Shared "with N% position" may live outside the cashtag window;
                # never inherit another ticker's from-to upsize delta.
                portfolio_allocation_pct = infer_portfolio_allocation_pct(
                    raw_text,
                    allow_from_to=False,
                )

        entry_price = None
        if action == SignalAction.BUY:
            # Buys: only "$TICKER … at $X" (not a prior short's price before this tag).
            entry_price = _buy_entry_price(size_from, ticker)
            if entry_price is None and sizing_text:
                entry_price = _buy_entry_price(raw_text, ticker)

        return TradeSignal(
            source_tweet_id=source_tweet_id,
            ticker=ticker,
            action=action,
            confidence=confidence,
            strength=strength,
            score=score,
            raw_text=raw_text,
            suggested_trade_usd=0.0,
            sell_fraction=sell_fraction,
            target_portfolio_pct=target_portfolio_pct,
            sell_sizing_explicit=sell_sizing_explicit,
            buy_conviction=buy_conviction,
            portfolio_allocation_pct=portfolio_allocation_pct,
            entry_price=entry_price,
        )

    def _ml_usable(self, prediction: ActionPrediction) -> bool:
        if prediction.action == SignalAction.IGNORE:
            return False
        return (
            prediction.confidence >= self._ml_min_confidence
            and prediction.margin >= self._ml_min_margin
        )

    def _from_ml(
        self,
        *,
        raw_text: str,
        source_tweet_id: str,
        ticker: str,
        prediction: ActionPrediction,
        needs_review: bool = False,
        review_reason: str | None = None,
        sizing_text: str | None = None,
    ) -> TradeSignal:
        score = max(3, int(round(prediction.confidence * 10)))
        confidence = min(0.99, max(0.5, prediction.confidence))
        strength = RuleBasedSignalParser._strength_from_score(score)
        sell_fraction = None
        target_portfolio_pct = None
        sell_sizing_explicit = False
        buy_conviction = None
        portfolio_allocation_pct = None
        size_from = sizing_text or raw_text
        if prediction.action == SignalAction.SELL:
            target_portfolio_pct = infer_target_portfolio_pct(size_from)
            if target_portfolio_pct is None and sizing_text:
                target_portfolio_pct = infer_target_portfolio_pct(raw_text)
            local_explicit = bool(sizing_text) and has_explicit_sell_sizing(sizing_text)
            tweet_explicit = has_explicit_sell_sizing(raw_text)
            sell_sizing_explicit = local_explicit or tweet_explicit
            if target_portfolio_pct is None:
                fraction_text = (
                    sizing_text
                    if local_explicit
                    else raw_text
                    if tweet_explicit
                    else size_from
                )
                sell_fraction = infer_sell_fraction(
                    fraction_text,
                    default_fraction=self._rules.default_sell_fraction,
                )
            else:
                sell_fraction = None
        elif prediction.action == SignalAction.BUY:
            buy_conviction = infer_buy_conviction(size_from)
            if sizing_text is not None and buy_conviction == BuyConviction.STANDARD:
                tweet_conviction = infer_buy_conviction(raw_text)
                if tweet_conviction != BuyConviction.STANDARD:
                    buy_conviction = tweet_conviction
            portfolio_allocation_pct = infer_portfolio_allocation_pct(size_from)
            if portfolio_allocation_pct is None and sizing_text:
                portfolio_allocation_pct = infer_portfolio_allocation_pct(
                    raw_text,
                    allow_from_to=False,
                )

        entry_price = None
        if prediction.action == SignalAction.BUY:
            entry_price = _buy_entry_price(size_from, ticker)
            if entry_price is None and sizing_text:
                entry_price = _buy_entry_price(raw_text, ticker)

        return TradeSignal(
            source_tweet_id=source_tweet_id,
            ticker=ticker,
            action=prediction.action,
            confidence=confidence,
            strength=strength,
            score=score,
            raw_text=raw_text,
            suggested_trade_usd=0.0,
            sell_fraction=sell_fraction,
            target_portfolio_pct=target_portfolio_pct,
            sell_sizing_explicit=sell_sizing_explicit,
            buy_conviction=buy_conviction,
            portfolio_allocation_pct=portfolio_allocation_pct,
            entry_price=entry_price,
            needs_review=needs_review,
            review_reason=review_reason,
        )

    @property
    def known_tickers(self) -> set[str]:
        return self._rules.known_tickers
