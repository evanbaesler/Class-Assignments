clc; clear; close all

% Q1
A = 10e-6;
fr = 1000;
fc = 1;
fs = 500e3;
t = 0:1/fs:3;

% Input signal and noise
noise = 50e-9*sqrt(fs/2)*randn(size(t));
vin = A*cos(2*pi*fr*t) + noise;

% Switching demodulator
s = sign(cos(2*pi*fr*t));
v1 = s.*vin;

% Low-pass filter
[b,a] = butter(1,fc/(fs/2));
vout = -10*filter(b,a,v1);

% Plot input
figure;
subplot(2,1,1);
plot(t(t<0.005)*1000,vin(t<0.005)*1e6);
title('Input Signal with Noise');
xlabel('Time (ms)');
ylabel('Voltage (uV)');
grid on;

% Plot output
subplot(2,1,2);
plot(t,vout*1e6);
title('Lock-in Amplifier Output');
xlabel('Time (s)');
ylabel('Voltage (uV)');
grid on;

% Q5

n = 1:2:100001;
THD = 1;

for Q = 1:0.01:10
    total = 0;

    for k = n
        if k ~= 3
            H = 1/(1 + Q^2*(k/3 - 3/k)^2);
            total = total + (H/k)^2;
        end
    end

    THD = 3*sqrt(total);

    if THD < 0.01
        break
    end
end

fprintf('Q = %.2f\n', Q);
fprintf('THD = %.4f%%\n', THD*100);
