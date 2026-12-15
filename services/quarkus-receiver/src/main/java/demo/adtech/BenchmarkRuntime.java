package demo.adtech;

import io.netty.channel.EventLoopGroup;
import io.quarkus.netty.MainEventLoopGroup;
import io.quarkus.runtime.Startup;
import io.quarkus.runtime.ImageMode;
import io.quarkus.opentelemetry.runtime.config.build.OTelBuildConfig;
import io.quarkus.micrometer.runtime.config.MicrometerConfig;
import io.quarkus.vertx.http.runtime.VertxHttpConfig;
import jakarta.annotation.PostConstruct;
import jakarta.enterprise.context.ApplicationScoped;
import jakarta.enterprise.inject.Instance;
import jakarta.inject.Inject;
import java.util.Map;

@Startup
@ApplicationScoped
public class BenchmarkRuntime {
    @Inject OTelBuildConfig otel;
    @Inject MicrometerConfig micrometer;
    @Inject VertxHttpConfig http;
    @Inject Instance<io.opentelemetry.api.OpenTelemetry> telemetry;
    @Inject Instance<io.micrometer.core.instrument.MeterRegistry> registries;
    @Inject BidPublisher publisher;
    @Inject BenchmarkSettings settings;
    @Inject @MainEventLoopGroup EventLoopGroup mainGroup;
    @PostConstruct void validate() {
        RuntimeEvidence.requireControlled(System.getenv("BENCHMARK_TELEMETRY_PROFILE"));
        if (otel.enabled() || micrometer.enabled() || http.accessLog().enabled()) throw new IllegalStateException(
                "controlled benchmark requires build-time OTel/Micrometer disabled and HTTP access log disabled");
    }
    public Map<String,Object> snapshot(io.vertx.core.Vertx vertx) {
        int loops = 0;
        for (var ignored : mainGroup) loops++;
        // The HTTP deployment can use fewer event loops than the shared Vert.x pool.
        var context = io.vertx.core.Vertx.currentContext();
        int httpInstances = context == null ? 0 : context.getInstanceCount();
        if (httpInstances < 1 || httpInstances > loops) {
            throw new IllegalStateException("Cannot verify HTTP deployment size");
        }
        boolean measured=vertx.isMetricsEnabled();
        if (measured || !telemetry.isUnsatisfied() || !registries.isUnsatisfied()) throw new IllegalStateException(
                "controlled telemetry runtime proof failed: unexpected Vert.x metrics or OTel/MeterRegistry bean");
        Map<String,Object> parallelism=RuntimeEvidence.object("control","QUARKUS_HTTP_IO_THREADS",
                "requested",RuntimeEvidence.requestedInt("QUARKUS_HTTP_IO_THREADS",2),"effective",httpInstances,
                "event_loop_pool_size",loops,
                "evidence","HTTP deployment size from the serving Vert.x context; shared pool size from @MainEventLoopGroup");
        return RuntimeEvidence.snapshot(ImageMode.current().isNativeImage()?"quarkus-native":"quarkus-jvm",settings.deliveryMode(),
                RuntimeEvidence.controlledTelemetry("running fixed OTelBuildConfig.enabled=false, MicrometerConfig.enabled=false; VertxHttpConfig accessLog=false; no CDI OpenTelemetry/MeterRegistry; public Vertx.isMetricsEnabled=false"),
                parallelism,publisher.producerRuntime(),publisher.pipeline(),ImageMode.current().isNativeImage());
    }
}
