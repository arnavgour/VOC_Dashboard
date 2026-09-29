# import serial
# import time

# # Change this to your actual port
# PORT = "COM6"       # Windows: "COM3", "COM4" etc.
#                     # Mac/Linux: "/dev/ttyACM0" or "/dev/ttyUSB0"
# BAUD = 115200

# try:
#     ser = serial.Serial(PORT, BAUD, timeout=1)
#     time.sleep(2)  # wait for Wio to initialize
#     print(f"Connected to {PORT}")

#     # Test LCD commands
#     print("Turning LCD on...")
#     ser.write(b"LCD,on\n")
#     time.sleep(1)

#     print("Sending text...")
#     ser.write(b"LCD,Hello World\n")
#     time.sleep(2)

#     print("Sending prediction...")
#     ser.write(b"PRED,Arnav,87.3%\n")
#     time.sleep(2)

#     print("Turning LCD off...")
#     ser.write(b"LCD,off\n")
#     time.sleep(1)

#     ser.close()
#     print("Done!")

# except serial.SerialException as e:
#     print(f"Error: {e}")
#     print("Check your PORT name and make sure Wio is connected")


import serial
import time

PORT = 'COM6'
BAUD = 115200

ser = serial.Serial(PORT, BAUD, timeout=1)
time.sleep(2)

ser.write(b"LCD,Hello World\n")
time.sleep(2)

ser.write(b"PRED,Arnav 87.3%\n")
time.sleep(2)

ser.write(b"LCD,off\n")
ser.close()