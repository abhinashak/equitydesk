package trading.config;

import org.w3c.dom.Element;
import javax.xml.parsers.DocumentBuilderFactory;
import java.nio.file.Path;

/** Loads every gate switch and threshold from config/gates.xml. */
public final class GateConfigLoader {
 private GateConfigLoader(){}
 public static GateConfig load(Path path) throws Exception {
   Element e=DocumentBuilderFactory.newInstance().newDocumentBuilder().parse(path.toFile()).getDocumentElement();
   GateConfig d=GateConfig.defaults();
   return new GateConfig(
    b(e,"vix",d.vixEnabled()),b(e,"portfolio-stoploss",d.portfolioStopEnabled()),b(e,"stock-stoploss",d.stockStopEnabled()),
    b(e,"rebalance-churn",d.rebalanceChurnEnabled()),b(e,"trim-cooldown",d.trimCooldownEnabled()),b(e,"buy-cooldown",d.buyCooldownEnabled()),b(e,"minimum-order",d.minimumOrderEnabled()),
    i(e,"churn-days",d.churnDays()),i(e,"reb-reset-days",d.rebResetDays()),i(e,"max-cooldowns",d.maxCooldowns()),
    i(e,"trim-cooldown-days",d.trimCooldownDays()),n(e,"trim-override-pct",d.trimOverridePct()),
    i(e,"buy-cooldown-days",d.buyCooldownDays()),n(e,"buy-override-pct",d.buyOverridePct()),
    n(e,"min-order-value",d.minOrderValue()),n(e,"min-shares",d.minShares()),
    n(e,"vix-rise-max",d.vixRiseMax()),n(e,"vix-rise-roc",d.vixRiseRoc()),i(e,"vix-rise-days",d.vixRiseDays()),
    n(e,"vix-fall-max",d.vixFallMax()),n(e,"vix-fall-roc",d.vixFallRoc()),i(e,"vix-fall-days",d.vixFallDays()),
    n(e,"trim-exposure",d.trimExposure()),n(e,"buy-exposure",d.buyExposure()),n(e,"cash-interest-rate",d.cashInterestRate()),
    n(e,"cost-bps",d.costBps()),n(e,"stt-rate",d.sttRate()));
 }
 private static String a(Element e,String k){return e.hasAttribute(k)?e.getAttribute(k):null;}
 private static boolean b(Element e,String k,boolean d){String v=a(e,k);return v==null?d:Boolean.parseBoolean(v);}
 private static int i(Element e,String k,int d){String v=a(e,k);return v==null?d:Integer.parseInt(v);}
 private static double n(Element e,String k,double d){String v=a(e,k);return v==null?d:Double.parseDouble(v);}
}
