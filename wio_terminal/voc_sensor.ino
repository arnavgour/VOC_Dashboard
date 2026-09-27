/*
 * Wio Terminal -> USB serial CSV, for the VOC Dashboard.
 *
 * Prints newline-delimited sensor CSV. The PC may write commands back:
 *   LCD,on          turn the screen on (Classify tab)
 *   LCD,off         blank the screen and cut the backlight
 *   PRED,label,55.0 show the live smell prediction
 *
 * Flash this sketch with the Seeed Wio Terminal board package
 * (TFT_eSPI / Seeed_Arduino_LCD is bundled). Replace readSensors()
 * with your real BME / SGP / MiCS calls.
 */

#include "TFT_eSPI.h"

#ifndef LCD_BACKLIGHT
#define LCD_BACKLIGHT 72
#endif

const unsigned long SAMPLE_INTERVAL_MS = 500;  // 2 Hz

TFT_eSPI tft;
bool lcdOn = false;
String lastPredItem = "";
float lastPredConf = -1;

struct Reading {
  float temp;   // degC
  float humd;   // %RH
  float pres;   // kPa
  float co2;    // ppm (eCO2)
  float voc1;   // raw VOC counts
  float voc2;   // VOC index / ratio
  float no2;    // ppm
  float eth;    // ppm
  float co;     // ppm
};

void readSensors(Reading &r) {
  // TODO: replace with real sensor reads, e.g. BME680 + SGP30/41 + MiCS-6814.
  r.temp = 30.21;
  r.humd = 41.10;
  r.pres = 101.75;
  r.co2  = 11267;
  r.voc1 = 32881;
  r.voc2 = 2.49;
  r.no2  = 2.05;
  r.eth  = 2.71;
  r.co   = 2.76;
}

void setBacklight(bool on) {
  pinMode(LCD_BACKLIGHT, OUTPUT);
  digitalWrite(LCD_BACKLIGHT, on ? HIGH : LOW);
}

void drawClassify(const String &item, float conf) {
  if (!lcdOn) return;
  if (item == lastPredItem && fabs(conf - lastPredConf) < 0.05) return;
  lastPredItem = item;
  lastPredConf = conf;

  tft.fillScreen(TFT_BLACK);
  tft.setTextDatum(TL_DATUM);
  tft.setTextColor(0x7BEF, TFT_BLACK);
  tft.drawString("CLASSIFY", 12, 10, 2);

  String label = item;
  if (label.length() > 18) {
    label = label.substring(0, 17) + ".";
  }
  tft.setTextDatum(MC_DATUM);
  tft.setTextColor(TFT_WHITE, TFT_BLACK);
  tft.drawString(label, 160, 100, 4);

  tft.setTextColor(TFT_CYAN, TFT_BLACK);
  tft.drawString(String(conf, 0) + "%", 160, 148, 4);

  int bar = (int)constrain(conf * 2.8, 0.0, 280.0);
  tft.drawRect(20, 200, 280, 16, 0x4208);
  if (bar > 0) {
    tft.fillRect(20, 200, bar, 16, TFT_CYAN);
  }
}

void enableLcd() {
  lcdOn = true;
  lastPredItem = "";
  lastPredConf = -1;
  setBacklight(true);
  drawClassify("Listening", 0);
}

void disableLcd() {
  lcdOn = false;
  lastPredItem = "";
  lastPredConf = -1;
  tft.fillScreen(TFT_BLACK);
  setBacklight(false);
}

void handleCommand(const String &line) {
  if (line == "LCD,on") {
    enableLcd();
    return;
  }
  if (line == "LCD,off") {
    disableLcd();
    return;
  }
  if (!line.startsWith("PRED,")) return;

  int c1 = line.indexOf(',');
  int c2 = line.indexOf(',', c1 + 1);
  if (c1 < 0) return;
  String item = (c2 > c1) ? line.substring(c1 + 1, c2) : line.substring(c1 + 1);
  float conf = (c2 > c1) ? line.substring(c2 + 1).toFloat() : 0;
  if (!lcdOn) enableLcd();
  drawClassify(item, conf);
}

void pollSerial() {
  static String buf;
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n' || c == '\r') {
      if (buf.length()) handleCommand(buf);
      buf = "";
    } else if (buf.length() < 96) {
      buf += c;
    }
  }
}

void setup() {
  Serial.begin(115200);
  while (!Serial) {
    delay(10);
  }
  tft.begin();
  tft.setRotation(3);
  tft.fillScreen(TFT_BLACK);
  setBacklight(false);

  delay(200);
  Serial.println("temp,humd,pres,co2,voc1,voc2,no2,eth,co");
}

void loop() {
  pollSerial();

  static unsigned long last = 0;
  unsigned long now = millis();
  if (now - last < SAMPLE_INTERVAL_MS) {
    return;
  }
  last = now;

  Reading r;
  readSensors(r);

  Serial.print(r.temp, 2); Serial.print(',');
  Serial.print(r.humd, 2); Serial.print(',');
  Serial.print(r.pres, 2); Serial.print(',');
  Serial.print(r.co2,  0); Serial.print(',');
  Serial.print(r.voc1, 0); Serial.print(',');
  Serial.print(r.voc2, 2); Serial.print(',');
  Serial.print(r.no2,  2); Serial.print(',');
  Serial.print(r.eth,  2); Serial.print(',');
  Serial.println(r.co, 2);
}
