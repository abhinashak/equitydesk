package trading.scxml;

import org.apache.commons.scxml2.SCXMLExecutor;
import org.apache.commons.scxml2.TriggerEvent;
import org.apache.commons.scxml2.env.SimpleDispatcher;
import org.apache.commons.scxml2.env.SimpleErrorReporter;
import org.apache.commons.scxml2.env.jexl.JexlEvaluator;
import org.apache.commons.scxml2.io.SCXMLReader;
import org.apache.commons.scxml2.model.SCXML;
import trading.config.GateConfig;
import java.net.URL;

/** Runs the declarative day-state machine. One executor is created per trading session. */
public final class ScxmlDayFlow {
 public enum Path { IMMEDIATE, SCHEDULED, NO_ACTION }
 private static final SCXML MODEL=loadModel();
 private static SCXML loadModel() {
   try {
     URL resource=ScxmlDayFlow.class.getResource("/scxml/trading-day.scxml");
     if(resource==null) throw new IllegalStateException("Missing /scxml/trading-day.scxml");
     return SCXMLReader.read(resource);
   } catch(Exception e) { throw new ExceptionInInitializerError(e); }
 }
 public Path route(boolean immediate, boolean scheduled, boolean gatesPassed, GateConfig config) throws Exception {
   SCXMLExecutor executor=new SCXMLExecutor(new JexlEvaluator(),new SimpleDispatcher(),new SimpleErrorReporter());
   executor.setStateMachine(MODEL);
   executor.getRootContext().set("immediate",immediate);
   executor.getRootContext().set("scheduled",scheduled);
   executor.getRootContext().set("gatesPassed",gatesPassed);
   executor.getRootContext().set("vixEnabled",config.vixEnabled());
   executor.getRootContext().set("portfolioStopEnabled",config.portfolioStopEnabled());
   executor.getRootContext().set("stockStopEnabled",config.stockStopEnabled());
   executor.getRootContext().set("rebalanceChurnEnabled",config.rebalanceChurnEnabled());
   executor.getRootContext().set("trimCooldownEnabled",config.trimCooldownEnabled());
   executor.getRootContext().set("buyCooldownEnabled",config.buyCooldownEnabled());
   executor.getRootContext().set("minimumOrderEnabled",config.minimumOrderEnabled());
   executor.go();
   executor.triggerEvent(new TriggerEvent("day.begin",TriggerEvent.SIGNAL_EVENT));
   return Path.valueOf(String.valueOf(executor.getGlobalContext().get("route")));
 }
}
