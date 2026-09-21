/*
 * Wio Terminal -> USB serial CSV, for the VOC Dashboard.
 *
 * The dashboard expects newline-delimited CSV. Any line containing a
 * non-numeric token is treated as a header and redefines the column names, so
 * printing the header once at boot is enough.
 *
 * Replace the readSensors() body with your actual sensor calls. Column names
 * here match the defaults in .env.example; if you change them, update
 * FIELD_NAMES (and INT_FIELDS) to match.
 */

const unsigned long SAMPLE_INTERVAL_MS = 500;  // 2 Hz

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

void setup() {
  Serial.begin(115200);
  while (!Serial) {
    delay(10);
  }
  delay(200);
  Serial.println("temp,humd,pres,co2,voc1,voc2,no2,eth,co");
}

void loop() {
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
