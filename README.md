Modocle
=======

A modular, ultra-low-power ATtiny + OLED user-interface building block.

In many projects, you need a microcontroller with a display and buttons, paired
with sub-microamp deep sleep (< 0.1 µA). Modocle provides a complete,
compact front-end with a 1.3" power-gated OLED, 4 tactile buttons, LiPo
charging, and flexible I/O; unused features can simply be left unpopulated
to keep costs and power draw minimal.

Features
  * Uses 20 pin attiny (e.g. [attiny806], [attiny816], [attiny1606],
    [attiny1616]) with a choice of various flash and SRAM provisions while
    also using super-low power in deep sleep (less than 0.1 Microamps).
  * LiPo battery (with polarity select), USB-C chargeable.
    Can also be configured with solder bridges to be directly USB powered
    without battery, or just powered with other batteries without charging.
  * 128x64 pixel 1.3" OLED display (SH1106), that is actively power controlled,
    so can be powered off entirely in sleep mode (important as it has an
    internal charge pump).
  * 4 Buttons on the side of the board to build user-interfaces with buttons
    near the display.
  * 5 general purpose GPIO handed out with easy-to-solder and low profile
    contact fingers.
  * 2 special outputs/inputs, that can be configured to either be an
    Open Drain output for higher currents or a transistor input for
    low-voltage digital signals.
  * UART wired out on solder fingers.
  * Programmable via UPDI with connector at the edge of the board for easy
    access in the field (solder or pogo pins)
  * 32.768 kHz crystal fitted for use in the RTC (can be left out if not
    needed).

![](img/render.png)

<img src="img/schematic.svg"/>

[attiny806]: https://www.microchip.com/en-us/product/ATtiny806
[attiny816]: https://www.microchip.com/en-us/product/ATtiny816
[attiny1606]: https://www.microchip.com/en-us/product/ATtiny1606
[attiny1616]: https://www.microchip.com/en-us/product/ATtiny1616
