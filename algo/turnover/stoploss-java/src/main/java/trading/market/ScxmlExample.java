package trading.market;

import org.apache.commons.scxml2.Context;
import org.apache.commons.scxml2.SCXMLExecutor;
import org.apache.commons.scxml2.TriggerEvent;
import org.apache.commons.scxml2.env.SimpleDispatcher;
import org.apache.commons.scxml2.env.SimpleErrorReporter;
import org.apache.commons.scxml2.env.jexl.JexlContext;
import org.apache.commons.scxml2.env.jexl.JexlEvaluator;
import org.apache.commons.scxml2.io.SCXMLReader;
import org.apache.commons.scxml2.model.Data;
import org.apache.commons.scxml2.model.SCXML;
import org.apache.commons.scxml2.model.EnterableState;

import java.net.URL;
import java.util.List;

public class ScxmlExample {

    public static void main(String[] args) throws Exception {

        // 1. Load SCXML definition
        URL scxmlUrl = ScxmlExample.class.getResource("/scxml/trading-day.scxml");

        // 2. Create executor
        SCXMLExecutor executor = new SCXMLExecutor(
                new JexlEvaluator(),  new SimpleDispatcher(), new SimpleErrorReporter() );
        SCXML stateMachine = SCXMLReader.read(scxmlUrl);
        executor.setStateMachine(stateMachine);
        JexlContext context = new JexlContext();
        executor.setRootContext(context);
        executor.go();

        record Record(String symbol, double price, int quantity) {}
        List<Record> records = List.of(
                new Record("NIFTY", 24500.0, 50),
                new Record("BANKNIFTY", 52100.0, 25)
        );
        executor.getRootContext().set("records", records);
        executor.getRootContext().set("records", records);

        if (stateMachine.getDatamodel() != null) {
            stateMachine.getDatamodel().getData().forEach(data ->
                    System.out.println(data.getId() + " -> expr=" + data.getExpr()));
        }
        List<Record> recordsR = (List<Record>) executor.getRootContext().get("records");
        System.out.println(recordsR.get(0).price);

        printState(executor);

        // 6. Send first event
        System.out.println("\nSending: validate");
        executor.triggerEvent( new TriggerEvent("validate", TriggerEvent.SIGNAL_EVENT) );
        printState(executor);

        // 7. Send second event
        System.out.println("\nSending: execute");
        executor.triggerEvent( new TriggerEvent("execute", TriggerEvent.SIGNAL_EVENT) );
        printState(executor);
    }

    private static void printState(SCXMLExecutor executor) {

        for (EnterableState state :
                executor.getStatus().getStates()) {

            System.out.println("Current state: " + state.getId());
        }

        System.out.println(
                "Finished: " + executor.getStatus().isFinal()
        );
    }
}