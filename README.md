# Diffy pick

The Uno runs the pick with GRBL. The Mega runs the fret carriages.

## Uno

Install PlatformIO once.

```
python -m pip install platformio
```

Plug in only the Uno and run this from the repo folder.

```
cd firmware
python -m platformio run -t upload
```

If the upload times out, unplug the motor power and try again.

## Mega

Install the Arduino CLI and the AccelStepper library once.

```
winget install --id ArduinoSA.CLI -e
arduino-cli core update-index
arduino-cli core install arduino:avr
arduino-cli lib install AccelStepper
```

Run this from the repo folder. Replace COM5 with the Mega's port.

```
arduino-cli compile --fqbn arduino:avr:mega firmware/frets
arduino-cli upload -p COM5 --fqbn arduino:avr:mega firmware/frets


or just use Arduino IDE
```
