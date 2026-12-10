// Fret carriages on the Mega, wired to the same pin numbers the Uno used. TMC2209 STEP/DIR at 1/8 step, EN tied low.
// Each carriage has its own home switch to GND on A0..A5.
// Serial 115200, one command per line:
//   H [i]        home all, or carriage i
//   M i steps    move to an absolute position
//   J i steps    move by an offset, allowed before homing
//   V speed acc  max speed (steps/s) and acceleration (steps/s^2)
// Reports "F p0 .. p5 homedmask switchmask" every 50 ms (unused carriages read 0).
#include <AccelStepper.h>

const uint8_t N = 5;  // 6 once the sixth carriage is in
const uint8_t HOME_PIN[6] = {A1, A4, A0, A2, A3, A5};  // switch pin for each driver, as wired
const bool FLIP[6] = {true, false, true, true, false, false};  // true if a carriage homes away from its switch
const long MAX_STEPS = 9000;
const float HOME_SPEED = 800;
const long BACKOFF = 100;

// Steps go straight to the port registers. digitalWrite is slow enough that six motors share too little CPU.
volatile uint8_t* stepPort[6];
volatile uint8_t* dirPort[6];
uint8_t stepMask[6], dirMask[6];

void pulse(uint8_t i, bool fwd) {
  if (fwd != FLIP[i]) *dirPort[i] |= dirMask[i];
  else *dirPort[i] &= ~dirMask[i];
  *stepPort[i] |= stepMask[i];
  delayMicroseconds(2);
  *stepPort[i] &= ~stepMask[i];
}

template <uint8_t I> void fwd() { pulse(I, true); }
template <uint8_t I> void bwd() { pulse(I, false); }

AccelStepper m[6] = {AccelStepper(fwd<0>, bwd<0>), AccelStepper(fwd<1>, bwd<1>), AccelStepper(fwd<2>, bwd<2>),
                     AccelStepper(fwd<3>, bwd<3>), AccelStepper(fwd<4>, bwd<4>), AccelStepper(fwd<5>, bwd<5>)};

enum { IDLE, CLEAR, SEEK };
uint8_t state[6];
uint8_t homed = 0;
char line[40];
uint8_t len = 0;
uint32_t lastReport = 0;

uint32_t lowSince[6];
bool lowNow[6];

// pressed only after reading low for 2 ms straight, so noise spikes don't count
void readSwitches() {
  uint32_t now = micros();
  for (uint8_t i = 0; i < 6; ++i) {
    bool low = digitalRead(HOME_PIN[i]) == LOW;
    if (low && !lowNow[i]) lowSince[i] = now;
    lowNow[i] = low;
  }
}

bool pressed(uint8_t i) { return lowNow[i] && micros() - lowSince[i] >= 2000; }

void startHome(uint8_t i) {
  homed &= ~(1 << i);
  if (pressed(i)) {
    m[i].setCurrentPosition(0);
    m[i].moveTo(BACKOFF * 3);
    state[i] = CLEAR;
  } else {
    m[i].setSpeed(-HOME_SPEED);
    state[i] = SEEK;
  }
}

void command(char* s) {
  char c = s[0];
  long a = 0, b = 0;
  int n = sscanf(s + 1, "%ld %ld", &a, &b);
  if (c == 'H') {
    for (uint8_t i = 0; i < N; ++i)
      if (n < 1 || i == a) startHome(i);
  } else if (c == 'J' && n == 2 && a >= 0 && a < N) {
    long t = m[a].targetPosition() + b;
    m[a].moveTo(homed >> a & 1 ? constrain(t, 0, MAX_STEPS) : t);  // unhomed jogs have no limits
    state[a] = IDLE;
  } else if (c == 'M' && n == 2 && a >= 0 && a < N && (homed >> a & 1)) {
    m[a].moveTo(constrain(b, 0, MAX_STEPS));
  } else if (c == 'V' && n == 2) {
    for (uint8_t i = 0; i < N; ++i) {
      m[i].setMaxSpeed(a);
      m[i].setAcceleration(b);
    }
  } else {
    Serial.println("ERR");
    return;
  }
  Serial.println("OK");
}

void setup() {
  Serial.begin(115200);
  for (uint8_t i = 0; i < 6; ++i) pinMode(HOME_PIN[i], INPUT_PULLUP);  // report every switch, even without a motor
  for (uint8_t i = 0; i < N; ++i) {
    uint8_t sp = 2 + 2 * i, dp = 3 + 2 * i;
    pinMode(sp, OUTPUT);
    pinMode(dp, OUTPUT);
    stepPort[i] = portOutputRegister(digitalPinToPort(sp));
    dirPort[i] = portOutputRegister(digitalPinToPort(dp));
    stepMask[i] = digitalPinToBitMask(sp);
    dirMask[i] = digitalPinToBitMask(dp);
    m[i].setMaxSpeed(2000);
    m[i].setAcceleration(20000);
  }
}

void loop() {
  static uint32_t lastRead = 0;
  if (micros() - lastRead >= 500) {  // switches every 0.5 ms leaves the loop free for stepping
    lastRead = micros();
    readSwitches();
  }
  for (uint8_t i = 0; i < N; ++i) {
    if (state[i] == SEEK) {
      if (pressed(i)) {
        m[i].setCurrentPosition(0);
        m[i].moveTo(BACKOFF);
        state[i] = IDLE;
        homed |= 1 << i;
      } else {
        m[i].runSpeed();
      }
    } else {
      m[i].run();
      if (state[i] == CLEAR && m[i].distanceToGo() == 0) startHome(i);
    }
  }
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      line[len] = 0;
      if (len) command(line);
      len = 0;
    } else if (len < sizeof(line) - 1) {
      line[len++] = c;
    }
  }
  static uint8_t wasRunning = 0;
  uint8_t running = 0;
  for (uint8_t i = 0; i < N; ++i)
    if (m[i].distanceToGo() != 0) running |= 1 << i;
  bool stopped = wasRunning & ~running;  // report the moment a carriage arrives, not up to 50 ms later
  wasRunning = running;
  uint32_t now = millis();
  if (now - lastReport >= 50 || stopped) {
    lastReport = now;
    Serial.print('F');
    for (uint8_t i = 0; i < 6; ++i) {
      Serial.print(' ');
      Serial.print(i < N ? m[i].currentPosition() : 0);
    }
    uint8_t sw = 0;
    for (uint8_t i = 0; i < 6; ++i)
      if (pressed(i)) sw |= 1 << i;
    Serial.print(' ');
    Serial.print(homed);
    Serial.print(' ');
    Serial.println(sw);
  }
}
