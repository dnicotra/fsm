# Guides

Task-oriented pages, each about one topic in depth.

<div class="grid cards" markdown>

-   **[Wrapping instruments](instruments.md)**

    Drivers, blocking I/O, locks, lost connections, slow operations, reconnecting.

-   **[Rules and interlocks](rules.md)**

    `.when()` and guards in depth, stale information, hysteresis, transitional states,
    rule loops.

-   **[Long commands and interruption](commands.md)**

    What a machine does while a command runs; rules, `stop` and `abort` interrupting it;
    writing callbacks that can be interrupted.

-   **[Event arguments](arguments.md)**

    Events that carry values: declaring and checking them, the forms of the web UI.

-   **[Parameters](parameters.md)**

    `Monitored` and `Setting`, types, validation, quality, deadbands, large values.

-   **[Ownership and partitioning](ownership.md)**

    Sharing a lab: leases, propagation, exclude/include, manual mode.

-   **[Panels and synoptics](panels.md)**

    The three levels of UI customisation, the `<sm-*>` elements, hot reload.

-   **[Integrating a DAQ](daq.md)**

    Keep bulk data out of labfsm; wrap your acquisition software instead.

-   **[Testing](testing.md)**

    Fixtures, simulated instruments, fault injection.

-   **[Deployment](deployment.md)**

    NATS, `deploy.yaml`, systemd services, what happens when things fail.

-   **[Exporting data](exporters.md)**

    Prometheus and InfluxDB, and writing your own exporter.

-   **[Troubleshooting](troubleshooting.md)**

    Common problems and their fixes.

</div>
