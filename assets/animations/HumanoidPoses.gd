extends RefCounted
## Each looping pose has a period in seconds and two keyframes in anatomical degrees.

const SERIES := {
	"idle": [2.8,
		{},
		{},
	],
	"walk": [0.95,
		{
			"leftUpperLeg": Vector3(-23, 0, 0),
			"rightUpperLeg": Vector3(23, 0, 0),
			"rightLowerLeg": Vector3(29, 0, 0),
			"leftUpperArm": Vector3(13, 0, 0),
			"rightUpperArm": Vector3(-13, 0, 0),
		},
		{
			"leftUpperLeg": Vector3(23, 0, 0),
			"rightUpperLeg": Vector3(-23, 0, 0),
			"leftLowerLeg": Vector3(29, 0, 0),
			"leftUpperArm": Vector3(-13, 0, 0),
			"rightUpperArm": Vector3(13, 0, 0),
		},
	],
	"think": [2.6,
		{
			"head": Vector3(-5, 8, -6),
			"rightUpperArm": Vector3(-38, 0, -12),
			"rightLowerArm": Vector3(-65, -8, -10),
		},
		{
			"head": Vector3(-3, 15, -8),
			"rightUpperArm": Vector3(-39, 0, -12),
			"rightLowerArm": Vector3(-69, -8, -8),
		},
	],
	"speak": [0.85,
		{
			"head": Vector3(-3, 2, -2),
			"leftLowerArm": Vector3(-26, 0, 0),
		},
		{
			"head": Vector3(4, -3, 2),
			"leftLowerArm": Vector3(-16, 0, 0),
		},
	],
	"work": [0.75,
		{
			"head": Vector3(10, 0, 0),
			"leftUpperArm": Vector3(-43, 0, 0),
			"rightUpperArm": Vector3(-34, 0, 0),
			"leftLowerArm": Vector3(-30, 0, 0),
		},
		{
			"head": Vector3(8, -4, 0),
			"rightUpperArm": Vector3(-43, 0, 0),
			"leftUpperArm": Vector3(-34, 0, 0),
			"rightLowerArm": Vector3(-30, 0, 0),
		},
	],
	"remind": [0.85,
		{
			"rightUpperArm": Vector3(-12, 0, -117),
			"rightLowerArm": Vector3(-17, 0, -29),
		},
		{
			"rightUpperArm": Vector3(-12, 0, -111),
			"rightLowerArm": Vector3(-17, 0, -55),
		},
	],
	"confused": [1.9,
		{
			"head": Vector3(0, 12, 13),
			"rightLowerArm": Vector3(-24, 0, 0),
		},
		{
			"head": Vector3(2, -7, 9),
			"rightLowerArm": Vector3(-17, 0, 0),
		},
	],
}
