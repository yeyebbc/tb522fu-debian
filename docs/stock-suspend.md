# Stock suspend on the Lenovo TB522FU

The stock Android configuration selects Linux suspend-to-idle (`s2idle`) and enables Qualcomm low-power idle. During `s2idle`, the mainline port can use the standard PSCI CPU idle path to request the stock CPU, cluster and system power states. The stock device tree supplies the state encodings and latency data. [Linux system sleep states](https://docs.kernel.org/admin-guide/pm/sleep-states.html)

These findings come from static inspection of the stock device tree, shipped Android configuration, kernel modules and platform firmware. Actual residency, wake reliability and the cause of the Debian suspend reset still require measurements on the tablet.

## Idle topology

| Idle state | Scope | PSCI parameter | Entry + exit latency | Minimum residency |
| --- | --- | --- | --- | --- |
| C4 | CPU, six-core cluster | `0x00000004` | 222 µs | 560 µs |
| C4 | CPU, two-core cluster | `0x00000004` | 302 µs | 686 µs |
| CL5 | Either CPU cluster | `0x01000054` | 4,133 µs | 9,144 µs |
| SS3 (`apps-pc`) | System | `0x0200c354` | 7,200 µs | 10,150 µs |

The stock topology attaches each CPU to its cluster and the two clusters to the system domain. Its dedicated `enter_s2idle` callback can select a shared domain state when the CPU and domain constraints allow it. The hypervisor checks topology before forwarding a CPU suspend request to secure firmware. Secure firmware validates the power state and selects the relevant timer and wake path. Its interface also exposes a distinct PSCI `SYSTEM_SUSPEND` handler, while the stock Android boot policy selects `s2idle`.

## Linux and firmware responsibilities

1. Android's Sun boot script selects `s2idle`. The vendor Power HAL sends separate interactive display-on and display-off hints. Those hints update display policy.
2. On the stock APPS RPMh controller's domain power-off notification, the driver checks for pending active and fast-path transactions and flushes queued SLEEP and WAKE resource votes. Busy or failed transactions can veto the transition. The stock fast-path client also has separate SLEEP and WAKE votes for DDR and LLCC resources (`MC4` and `SH5`).
3. The PSCI path hands off the selected idle state. AOP firmware coordinates resource collapse and restoration. Whether system idle allows CX and DDR to collapse depends on outstanding resource votes.
4. After wake, the display driver's system resume restores saved atomic state. Its suspend counterpart deactivates active CRTCs, drains display work and balances the runtime power reference to permit collapse. The Lenovo internal panel variants use DSI video mode. The vendor's separate early display wake hint is gated on command-mode encoders.

The PSCI parameter and Linux idle counters establish the requested state. Qualcomm CPUSS counts and residency can establish CL5 or SS3 entry, while AOP sleep and DDR statistics show which resources actually collapsed. The stock system-power monitor also identifies clients with outstanding CX, DDR or AOSS votes, which can help distinguish a blocked collapse from a failed wake.

## Wake sources

- **PMIC RTC and Power key.** Both use the PMK8550 SPMI arbiter, PDC pin 1 and GIC SPI index `0x2ea`. The RTC alarm and Power key are distinct PMIC child interrupts. The RTC declares its alarm wake IRQ and the Power driver arms its IRQ for sleep.
- **Keyboard dock.** Stock suspend arms the dedicated UART-wake and plug-detect IRQs. Resume disables the suspend-only UART IRQ and removes both wake arms. The stock wiring uses TLMM GPIO 108 for UART wake, GPIO 43 for plug detection and GPIO 11 for lid detection. The UART wake handler reports a PM wake event.
- **Touch and pen.** The shipped touch drivers have a separate gesture-wake path. The available configuration exposes controls for gestures and pen wake. Their enabled state depends on runtime settings.

## Port validation

Use the PMIC RTC for the first bounded battery test. Record the boot ID, the PMIC interrupt that woke the tablet, CPUSS and AOP counter deltas, and elapsed time from the difference between the boottime and monotonic clocks. A same-boot return with fresh physical frames and responsive inputs establishes more than a returning USB connection or an unchanged lock screen.

Compare C4, CL5 and SS3 selections with the same kernel, drivers and wake source where possible. An effective CPU wakeup latency limit of 500 µs admits C4 and excludes CL5 and SS3. A 5,000 µs limit also admits CL5. Hardware counters should confirm each selected depth. After the RTC path passes, exercise the Power key and dock separately, then repeat full desktop cycles and measure battery drain.

### CI116 battery results

The installed Debian 13 kernel was tested at the GNOME login screen using a PMIC RTC wake alarm and USB power disconnected. [CI116 build](https://github.com/yeyebbc/tb522fu-debian/actions/runs/45378631227)

| CPU wakeup latency limit | Result |
| --- | --- |
| 5,000 µs | Same-boot RTC wake after 20.36 seconds of estimated sleep. The login screen returned and responded to touch and Space before USB was reconnected. Linux recorded 29 and 1 CL5 selections for the two clusters, and zero SS3 selections. |
| Unrestricted | Both traces ended at the `s2idle` request and the next connection found a new boot. The first trial included a Power press. In the repeat, the tablet restarted on battery before USB reconnection, with the buttons and touchscreen untouched. |

Linux counts the genpd selection before the firmware idle call. The passing test establishes a working limited `s2idle` cycle. Physical CL5 residency and battery savings remain unmeasured. APSS, CX, DDR and AOSS firmware counters stayed unchanged during that cycle.

After the unrestricted repeat, the PMIC event log ended with a PS_HOLD hard reset and an RTC power-on event. The FIFO has no timestamps and this test had no pre-test FIFO snapshot, so the reset trigger remains unresolved. The regular systemd suspend and hibernate targets remained masked after the test.
