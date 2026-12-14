package trading.engine;

import trading.config.GateConfig;
import trading.domain.*;
import trading.gates.*;
import trading.ledger.*;
import trading.scxml.ScxmlDayFlow;

import java.time.LocalDate;
import java.util.*;

/**
 * Shared daily/backtest lifecycle. A date is processed identically in either clock mode.
 */
public final class TradingEngine {
    public interface GttManager {
        void refresh(LocalDate date, double ladderExposure, Map<String, Double> prices, Map<String, Double> shares);
    }

    public record DayResult(Decision decision, List<Order> generated, List<GateResult> gates, double cash,
                            double equity, int cooldownCounter) {
    }

    private final GateConfig c;
    private final ExposureState exposure = new ExposureState();
    private final TradeLedger trades = new TradeLedger();
    private final DailyLedger daily = new DailyLedger();
    private final MinimumOrderGate minOrder = new MinimumOrderGate();
    private final RebalanceChurnGate churn = new RebalanceChurnGate();
    private final TrimCooldownGate trimCooldown = new TrimCooldownGate();
    private final BuyCooldownGate buyCooldown = new BuyCooldownGate();
    private LocalDate lastImmediate, lastBuy, lastTrim;
    private double buyReference, trimReference;
    private int cooldownCounter;
    private double cash;
    private double interestAccrued;
    private boolean previousVixRiskOff;
    private LocalDate nextRebalanceNotBefore;
    private double appliedVixExposure = 1.0, appliedPortfolioStopExposure = 1.0;
    private final Map<String, Double> appliedStockExposure = new HashMap<>();

    public TradingEngine(GateConfig config, double initialCash) {
        c = config;
        cash = initialCash;
        exposure.applied(0);
    }

    public ExposureState exposure() {
        return exposure;
    }

    public TradeLedger trades() {
        return trades;
    }

    public DailyLedger daily() {
        return daily;
    }

    public DayResult process(DayInput in, GttManager gtt) throws Exception {
        if (gtt != null)
            gtt.refresh(in.date(), exposure.desired(), in.prices(), in.currentShares()); // day-start GTT ladder
        double interest = cash > 0 && c.cashInterestRate() > 0
                ? cash * c.cashInterestRate() * Math.max(0, in.calendarDaysSincePriorSession()) / 365d : 0;
        cash += interest;
        interestAccrued += interest;
        List<GateResult> gateLog = new ArrayList<>();
        Decision candidate = Decision.none("NO_SIGNAL");
        boolean gatesPassed = true;

        // Derive stop/VIX triggers internally; the adapter may also provide an explicit immediate event.
        boolean immediate = isImmediateSignal(in);
        // Evaluate the intent first. Its desired exposure survives a temporary execution block.
        if (immediate) {
            candidate = immediateDecision(in);
            if (candidate.kind() == Decision.Kind.DO_NOTHING) gatesPassed = false;
            else exposure.desired(candidate.targetExposure());
        } else if (in.scheduledRebalance()) {
            GateResult cg = churn.evaluate(c.rebalanceChurnEnabled(), lastImmediate, in.date(), cooldownCounter, c.maxCooldowns(), c.churnDays());
            gateLog.add(cg);
            boolean resetWait = c.rebalanceChurnEnabled() && nextRebalanceNotBefore != null && in.date().isBefore(nextRebalanceNotBefore);
            if ((resetWait || !cg.allowed()) && cooldownCounter < c.maxCooldowns()) {
                cooldownCounter++;
                gatesPassed = false;
                candidate = Decision.none(resetWait ? "REBALANCE_RESET_WAIT" : "REBALANCE_CHURN");
            } else {
                if (cooldownCounter >= c.maxCooldowns()) cooldownCounter = 0;
                candidate = Decision.normal(1);
            }
        }

        // SCXML chooses exactly one branch. Immediate signal always wins over a scheduled rebalance.
        ScxmlDayFlow.Path route = new ScxmlDayFlow().route(immediate, in.scheduledRebalance(), gatesPassed, c);
        Decision decision = route == ScxmlDayFlow.Path.NO_ACTION
                ? Decision.none(candidate.reason()) : candidate;

        if (c.portfolioStopEnabled())
            gateLog.add(new PortfolioStoplossGate().evaluate(true, in.benchmarkDesiredExposure(), appliedPortfolioStopExposure));
        if (c.stockStopEnabled()) for (var e : in.stockDesiredExposure().entrySet())
            gateLog.add(new StockStoplossGate().evaluate(true, e.getValue(), appliedStockExposure.getOrDefault(e.getKey(), 1d)));
        List<Order> generated = generateOrders(in, decision);
        generated.sort(Comparator.comparing((Order o) -> o.side() == Order.Side.SELL ? 0 : 1).thenComparing(Order::symbol));
        boolean hasSells = generated.stream().anyMatch(o -> o.side() == Order.Side.SELL);
        boolean hasBuys = generated.stream().anyMatch(o -> o.side() == Order.Side.BUY);
        boolean sellsAllowed = true, buysAllowed = true;
        if (hasSells) {
            GateResult cd = trimCooldown.evaluate(c.trimCooldownEnabled(), lastBuy, in.date(), c.trimCooldownDays(), in.benchmarkClose(), buyReference, c.trimOverridePct());
            gateLog.add(cd);
            sellsAllowed = cd.allowed();
        }
        if (hasBuys) {
            GateResult cd = buyCooldown.evaluate(c.buyCooldownEnabled(), lastTrim, in.date(), c.buyCooldownDays(), in.benchmarkClose(), trimReference, c.buyOverridePct());
            gateLog.add(cd);
            buysAllowed = cd.allowed();
        }
        List<Order> accepted = new ArrayList<>();
        for (Order o : generated) {
            if (o.side() == Order.Side.SELL && !sellsAllowed) continue;
            if (o.side() == Order.Side.BUY && !buysAllowed) continue;
            GateResult mg = minOrder.evaluate(c.minimumOrderEnabled(), o.shares(), o.amount(), c.minShares(), c.minOrderValue());
            gateLog.add(mg);
            if (!mg.allowed()) continue;
            double feeRate = c.costBps() / 10000d + c.sttRate();
            double qty = o.shares();
            if (o.side() == Order.Side.BUY) qty = Math.min(qty, Math.max(0, cash) / (o.price() * (1 + feeRate)));
            else qty = Math.min(qty, in.currentShares().getOrDefault(o.symbol(), 0d));
            if (qty <= 0) continue;
            Order fill = new Order(o.date(), o.symbol(), o.side(), qty, o.price(), qty * o.price(), qty * o.price() * feeRate, o.reason());
            accepted.add(fill);
            trades.append(fill);
            cash += o.side() == Order.Side.SELL ? fill.amount() * (1 - feeRate) : -fill.amount() * (1 + feeRate);
        }
        if (decision.kind() == Decision.Kind.DO_NOTHING || (!generated.isEmpty() && accepted.isEmpty()))
            exposure.permitted(exposure.applied());
        else exposure.permitted(decision.targetExposure());
        if (!accepted.isEmpty()) {
            if (accepted.stream().anyMatch(o -> o.side() == Order.Side.SELL)) {
                lastTrim = in.date();
                trimReference = in.benchmarkClose();
            }
            if (accepted.stream().anyMatch(o -> o.side() == Order.Side.BUY)) {
                lastBuy = in.date();
                buyReference = in.benchmarkClose();
            }
            if (c.vixEnabled() && in.vixRiskOff() && appliedVixExposure > c.trimExposure())
                appliedVixExposure = c.trimExposure();
            else if (c.vixEnabled() && previousVixRiskOff && !in.vixRiskOff() && appliedVixExposure < c.buyExposure())
                appliedVixExposure = c.buyExposure();
            if (c.portfolioStopEnabled()) appliedPortfolioStopExposure = in.benchmarkDesiredExposure();
            for (Order o : accepted)
                if (c.stockStopEnabled() && in.stockDesiredExposure().containsKey(o.symbol()))
                    appliedStockExposure.put(o.symbol(), in.stockDesiredExposure().get(o.symbol()));
            if (decision.immediate()) {
                lastImmediate = in.date();
                if (c.rebResetDays() > 0) nextRebalanceNotBefore = in.date().plusDays(c.rebResetDays());
            }
        }
        double holdings = in.holdingsValue();
        for (Order o : accepted)
            holdings += (o.side() == Order.Side.BUY ? 1 : -1) * o.shares() * in.markPrices().getOrDefault(o.symbol(), o.price());
        double equityNow = cash + holdings;
        if (!accepted.isEmpty() && equityNow > 0) exposure.applied(holdings / equityNow);
        daily.put(new DailyLedger.Snapshot(in.date(), cash, holdings, equityNow, interest, exposure.desired(), exposure.applied()));
        previousVixRiskOff = in.vixRiskOff();
        return new DayResult(decision, List.copyOf(generated), List.copyOf(gateLog), cash, equityNow, cooldownCounter);
    }

    private boolean isImmediateSignal(DayInput in) {
        if (in.immediateSignal()) return true;
        if (c.vixEnabled() && in.vixRiskOff() && appliedVixExposure > c.trimExposure()) return true;
        if (c.vixEnabled() && previousVixRiskOff && !in.vixRiskOff() && appliedVixExposure < c.buyExposure())
            return true;
        if (c.portfolioStopEnabled() && Math.abs(in.benchmarkDesiredExposure() - appliedPortfolioStopExposure) > 1e-9)
            return true;
        return c.stockStopEnabled() && in.stockDesiredExposure().entrySet().stream()
                .anyMatch(e -> Math.abs(e.getValue() - appliedStockExposure.getOrDefault(e.getKey(), 1d)) > 1e-9);
    }

    private Decision immediateDecision(DayInput in) {
        double portfolioTarget = c.portfolioStopEnabled() ? in.benchmarkDesiredExposure() : 1.0;
        double combinedTarget = Math.min(portfolioTarget, appliedVixExposure);
        if (c.vixEnabled() && in.vixRiskOff() && appliedVixExposure > c.trimExposure())
            return Decision.trim(Math.min(c.trimExposure(), portfolioTarget), "VIX_RISK_OFF");
        if (c.portfolioStopEnabled() && in.benchmarkDesiredExposure() < appliedPortfolioStopExposure)
            return Decision.trim(Math.min(in.benchmarkDesiredExposure(), appliedVixExposure), "PORTFOLIO_STOPLOSS");
        if (c.vixEnabled() && previousVixRiskOff && !in.vixRiskOff() && appliedVixExposure < c.buyExposure())
            return Decision.buy(Math.min(c.buyExposure(), portfolioTarget), "VIX_CONFIDENCE_RECOVERED");
        if (c.portfolioStopEnabled() && in.benchmarkDesiredExposure() > appliedPortfolioStopExposure)
            return Decision.buy(Math.min(in.benchmarkDesiredExposure(), appliedVixExposure), "PORTFOLIO_RECOVERY");
        if (c.stockStopEnabled() && in.stockDesiredExposure().entrySet().stream()
                .anyMatch(e -> Math.abs(e.getValue() - appliedStockExposure.getOrDefault(e.getKey(), 1d)) > 1e-9))
            return Decision.immediateNormal(combinedTarget, "STOCK_STOPLOSS");
        return Decision.none("IMMEDIATE_SIGNAL_WITHOUT_ACTION");
    }

    private List<Order> generateOrders(DayInput in, Decision d) {
        if (d.kind() == Decision.Kind.DO_NOTHING) return List.of();
        List<Order> out = new ArrayList<>();
        double equity = cash + in.holdingsValue();
        double scale = d.targetExposure();
        for (var e : in.targetWeights().entrySet()) {
            String sym = e.getKey();
            double px = in.prices().getOrDefault(sym, 0d);
            if (px <= 0) continue;
            double held = in.currentShares().getOrDefault(sym, 0d);
            double stockScale = c.stockStopEnabled() ? in.stockDesiredExposure().getOrDefault(sym, 1d) : 1d;
            double targetValue = equity * scale * stockScale * e.getValue();
            double targetShares = targetValue / px;
            double delta = targetShares - held;
            if (Math.abs(delta) < 1e-9) continue;
            Order.Side side = delta > 0 ? Order.Side.BUY : Order.Side.SELL;
            out.add(new Order(in.date(), sym, side, Math.abs(delta), px, Math.abs(delta) * px, d.reason()));
        }
        return out;
    }
}
