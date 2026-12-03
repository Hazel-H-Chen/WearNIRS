/***************************************************************************
  This is a library for the ADS1114 precision ADC

  Designed to work with all kinds of ADS1114 Breakout

  These sensors use I2C to communicate, 2 pins are required
  to interface.

  Written by Adrien Chapelet for IoThings
  Modified to support configurable I2C address
 ***************************************************************************/
 
#ifndef __ADS1114_H__
#define __ADS1114_H__

#include <Arduino.h>

/*=========================================================================
    I2C ADDRESS/BITS
    -----------------------------------------------------------------------*/
    #define ADS1114_ADDRESS_GND             (0x48)    // 1001 000 (ADDR = GND, default)
    #define ADS1114_ADDRESS_VDD             (0x49)    // 1001 001 (ADDR = VDD)
    #define ADS1114_ADDRESS_SDA             (0x4A)    // 1001 010 (ADDR = SDA)
    #define ADS1114_ADDRESS_SCL             (0x4B)    // 1001 011 (ADDR = SCL)

    // kept for backwards compatibility with existing code
    #define ADS1114_ADDRESS                 ADS1114_ADDRESS_GND
/*=========================================================================*/

class IO_ADS1114
{
 protected:
   // Instance-specific properties

 public:
  IO_ADS1114(uint8_t i2cAddress = ADS1114_ADDRESS_GND);
  void begin(void);
  int16_t readADC_SingleEnded (void);

 private:
  uint8_t _i2cAddress;
};

#endif
