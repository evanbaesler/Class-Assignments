%% HW 9
clc; clear; close all;

% AI USAGE NOTICE: I used AI to help with plotting the given transfer
% function, deriving the values myself.

%% Question 2
% Given values
fc = 10000; % Center frequency
Q = 20; % Quality factor
G = 1; % Passband gain
R = 10000; % Resistance

% Find component values
C = 1/(2*pi*R*fc);
Rd = Q*R;
K = G/Q;
Rg = R/K;

% Calculate wc
wc = 2*pi*fc;

% Transfer function
num = [-(K/(R*C)) 0];
den = [1 1/(Q*R*C) 1/(R^2*C^2)];

H = tf(num,den);

% Bode plot
figure;
bode(H);
grid on;
title('Tow-Thomas Bandpass Filter');

%% Question 3

% Given values
R2_R1 = 10;

% Normalized transfer function
% H(s) = (1 - 10*s*RC)/(1 + s*RC)
% Let RC = 1 for normalized frequency

num = [-R2_R1 1];
den = [1 1];

H = tf(num, den);

% Bode plot
figure;
bode(H);
grid on;
title('Bode Plot for R2/R1 = 10');