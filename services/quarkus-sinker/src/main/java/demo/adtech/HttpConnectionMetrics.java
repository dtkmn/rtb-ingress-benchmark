package demo.adtech;

import io.micrometer.core.instrument.Gauge;
import io.micrometer.core.instrument.Meter;
import io.micrometer.core.instrument.MeterRegistry;
import io.quarkus.vertx.http.HttpServerConfigCustomizer;
import io.vertx.core.http.HttpServerConfig;
import jakarta.inject.Singleton;

import java.util.concurrent.atomic.AtomicBoolean;

@Singleton
class HttpConnectionMetrics implements HttpServerConfigCustomizer {
    private final MeterRegistry registry;

    HttpConnectionMetrics(MeterRegistry registry) {
        this.registry = registry;
    }

    @Override
    public void customizeHttpServer(HttpServerConfig config) {
        bind(registry, config.getTcpHost(), config.getTcpPort());
    }

    // Quarkus 4.0.1 registers an HTTP gauge backed by an unused counter.
    // Vert.x 5 registers its live TCP gauge during bind, before serving requests.
    private static void bind(MeterRegistry registry, String host, int port) {
        String portId = Integer.toString(port);
        // Random ports keep their negative logical ID on TCP but use UNSET on HTTP.
        String httpPort = port > 0 ? portId : "UNSET";
        var bound = new AtomicBoolean();
        registry.config().onMeterAdded(meter -> {
            if (bound.get() || !(meter instanceof Gauge transport)) {
                return;
            }
            var id = transport.getId();
            if (!"tcp.active.connections".equals(id.getName())
                    || !"http".equals(id.getTag("protocol")) || !host.equals(id.getTag("host"))
                    || !portId.equals(id.getTag("port"))) {
                return;
            }
            var http = registry.find("http.server.active.connections").tag("server.port", httpPort).gauges();
            if (http.size() != 1 || !bound.compareAndSet(false, true)) {
                return;
            }

            Gauge original = http.iterator().next();
            var target = original.getId();
            // Vert.x 5 sends socket callbacks only to TCP. Keep its live duration and
            // byte distributions (protocol=http) and retire this listener's empty copies.
            removeInactiveMeter(registry, target, "http.server.connections", Meter.Type.LONG_TASK_TIMER);
            removeInactiveMeter(registry, target, "http.server.bytes.read", Meter.Type.DISTRIBUTION_SUMMARY);
            removeInactiveMeter(registry, target, "http.server.bytes.written", Meter.Type.DISTRIBUTION_SUMMARY);

            // Micrometer calls this listener before publishing the TCP gauge.
            // Use that gauge directly so the first scrape sees its live value.
            registry.remove(original);
            Gauge.builder(target.getName(), transport, Gauge::value)
                    .tags(target.getTags())
                    .description(target.getDescription())
                    .baseUnit(target.getBaseUnit())
                    .register(registry);
        });
    }

    private static void removeInactiveMeter(MeterRegistry registry, Meter.Id listener, String name, Meter.Type type) {
        for (Meter meter : registry.find(name).meters()) {
            var id = meter.getId();
            if (id.getType() == type && id.getTags().equals(listener.getTags())) {
                registry.remove(meter);
            }
        }
    }
}
